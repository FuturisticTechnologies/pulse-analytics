"""Drift detection and data profiling.

The suite in ``suite.py`` catches data that is *broken*: nulls where there
should be values, keys that do not join. Drift is the quieter problem. Every
row is valid, yet the data has changed shape - a category has vanished, the
number of distinct values has doubled, or a numeric average has moved far from
where it has been.

Each run this module profiles a short list of high-impact silver columns and
appends the profile to ``ops.column_profiles``. It then compares the current
profile with the recent history of the same columns and emits results in the
same shape as the quality checks, so they land in ``ops.data_quality_results``
and the run report.

Rules (defaults agreed on PULA-121):

    category disappearing   a category seen in any of the last 30 runs is absent
                            from the current run
    cardinality doubling    distinct count is more than 2x the trailing median
    distribution shift      the current mean is more than 3 standard deviations
                            from the mean of the trailing runs

Drift results are ``warning`` severity. They are recorded and shown on the
dashboard but do not stop the pipeline; alerting is a separate decision.

A column needs at least ``MIN_HISTORY`` prior runs before it can drift. Until
then every rule reports a pass with the reason, so a fresh table never raises a
false alarm.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from statistics import median

import pandas as pd

from pulse.db import Database
from pulse.logging_utils import get_logger

log = get_logger("etl.quality.drift")

HISTORY_RUNS = 30
MIN_HISTORY = 5
CARDINALITY_MULTIPLE = 2.0
Z_THRESHOLD = 3.0
NULL_LABEL = "(null)"

PROFILE_COLUMNS = [
    "run_id", "checked_at", "layer", "table_name", "column_name",
    "profile_kind", "category_value", "row_count", "distinct_count",
    "mean_value", "stddev_value",
]


@dataclass(frozen=True)
class ProfiledColumn:
    layer: str
    table: str
    column: str
    kind: str  # "category" or "numeric"


# High-impact silver columns. Start narrow and widen once the thresholds have
# been seen to behave on real runs.
PROFILED_COLUMNS: list[ProfiledColumn] = [
    ProfiledColumn("silver", "customers", "loyalty_tier", "category"),
    ProfiledColumn("silver", "orders", "status", "category"),
    ProfiledColumn("silver", "payments", "payment_method", "category"),
    ProfiledColumn("silver", "payments", "status", "category"),
    ProfiledColumn("silver", "products", "category", "category"),
    ProfiledColumn("silver", "payments", "amount", "numeric"),
]


# --------------------------------------------------------------------------- #
# Profiling - what the data looks like on this run
# --------------------------------------------------------------------------- #
def _profile_sql(col: ProfiledColumn) -> str:
    source = f"{col.layer}.{col.table}"
    if col.kind == "category":
        return (
            f"SELECT COALESCE(CAST({col.column} AS VARCHAR), '{NULL_LABEL}') AS category_value, "
            f"COUNT(*) AS row_count FROM {source} GROUP BY 1"
        )
    return (
        f"SELECT COUNT(*) AS row_count, AVG(CAST({col.column} AS DOUBLE)) AS mean_value, "
        f"STDDEV_SAMP(CAST({col.column} AS DOUBLE)) AS stddev_value FROM {source}"
    )


def profile_columns(db: Database, run_id: str, checked_at: datetime,
                    columns: list[ProfiledColumn] | None = None) -> pd.DataFrame:
    """Profile each configured column for this run. One row per category, or one
    row per numeric column."""
    rows: list[dict] = []
    for col in columns or PROFILED_COLUMNS:
        if not db.table_exists(col.layer, col.table):
            log.warning("drift: %s.%s not built, skipping", col.layer, col.table)
            continue
        frame = db.query(_profile_sql(col))
        base = {
            "run_id": run_id, "checked_at": checked_at, "layer": col.layer,
            "table_name": col.table, "column_name": col.column, "profile_kind": col.kind,
        }
        if col.kind == "category":
            distinct = len(frame)
            for rec in frame.itertuples(index=False):
                rows.append({**base, "category_value": rec.category_value,
                             "row_count": int(rec.row_count), "distinct_count": distinct,
                             "mean_value": None, "stddev_value": None})
        else:
            rec = frame.iloc[0]
            rows.append({**base, "category_value": "*", "row_count": int(rec.row_count or 0),
                         "distinct_count": None,
                         "mean_value": _float_or_none(rec.mean_value),
                         "stddev_value": _float_or_none(rec.stddev_value)})
    return pd.DataFrame(rows, columns=PROFILE_COLUMNS)


def _float_or_none(value) -> float | None:
    return None if value is None or pd.isna(value) else float(value)


def load_history(db: Database, checked_at: datetime) -> pd.DataFrame:
    """Profiles from the last HISTORY_RUNS runs strictly before this one."""
    if not db.table_exists("ops", "column_profiles"):
        return pd.DataFrame(columns=PROFILE_COLUMNS)
    stamp = checked_at.strftime("%Y-%m-%d %H:%M:%S")
    runs = db.query(
        f"SELECT DISTINCT run_id, checked_at FROM ops.column_profiles "
        f"WHERE checked_at < TIMESTAMP '{stamp}' ORDER BY checked_at DESC"
    )
    keep = runs["run_id"].head(HISTORY_RUNS).tolist()
    if not keep:
        return pd.DataFrame(columns=PROFILE_COLUMNS)
    quoted = ", ".join(f"'{rid}'" for rid in keep)
    return db.query(f"SELECT * FROM ops.column_profiles WHERE run_id IN ({quoted})")


# --------------------------------------------------------------------------- #
# Comparison - is today different from the recent past
# --------------------------------------------------------------------------- #
def _result(col, rule: str, status: str, observed: float, threshold: float,
            failed: int, total: int, details: str) -> dict:
    return {
        "layer": col.layer,
        "table_name": col.table,
        "check_name": f"drift: {col.column} {rule}",
        "dimension": "consistency",
        "severity": "warning",
        "status": status,
        "observed_value": round(float(observed), 4),
        "threshold_value": threshold,
        "failed_rows": failed,
        "total_rows": total,
        "details": details[:900],
    }


def evaluate_drift(current: pd.DataFrame, history: pd.DataFrame,
                   columns: list[ProfiledColumn] | None = None) -> list[dict]:
    """Compare one run's profile with history. Returns result dicts in the
    ``data_quality_results`` shape. Pure: no database access."""
    results: list[dict] = []
    for col in columns or PROFILED_COLUMNS:
        now = current[(current.table_name == col.table) & (current.column_name == col.column)]
        if now.empty:
            continue
        past = history[(history.table_name == col.table) & (history.column_name == col.column)]
        runs = past["run_id"].nunique() if not past.empty else 0
        if col.kind == "category":
            results.extend(_category_rules(col, now, past, runs))
        else:
            results.extend(_numeric_rules(col, now, past, runs))
    return results


def _insufficient(col, rule: str, runs: int, total: int) -> dict:
    return _result(col, rule, "pass", 0, 0, 0, total,
                   f"insufficient history: {runs} prior runs, need {MIN_HISTORY}")


def _category_rules(col, now: pd.DataFrame, past: pd.DataFrame, runs: int) -> list[dict]:
    total = int(now["row_count"].sum())
    rule = "category disappearing"
    if runs < MIN_HISTORY:
        return [_insufficient(col, rule, runs, total),
                _insufficient(col, "cardinality doubling", runs, total)]

    recent_values = set(past["category_value"])
    current_values = set(now["category_value"])
    missing = sorted(recent_values - current_values)
    disappearing = _result(
        col, rule, "fail" if missing else "pass", len(missing), 0,
        len(missing), total,
        ("categories no longer present: " + ", ".join(missing)) if missing
        else f"all {len(recent_values)} categories from the last {runs} runs are present",
    )

    distinct_now = int(now["distinct_count"].iloc[0])
    distinct_past = past.groupby("run_id")["distinct_count"].first().tolist()
    typical = median(distinct_past)
    doubled = typical > 0 and distinct_now >= CARDINALITY_MULTIPLE * typical
    cardinality = _result(
        col, "cardinality doubling", "fail" if doubled else "pass",
        distinct_now / typical if typical else 0, CARDINALITY_MULTIPLE,
        0, total,
        f"{distinct_now} distinct values against a trailing median of {typical:g}",
    )
    return [disappearing, cardinality]


def _numeric_rules(col, now: pd.DataFrame, past: pd.DataFrame, runs: int) -> list[dict]:
    total = int(now["row_count"].iloc[0])
    rule = "distribution shift"
    if runs < MIN_HISTORY:
        return [_insufficient(col, rule, runs, total)]

    mean_now = now["mean_value"].iloc[0]
    if mean_now is None or pd.isna(mean_now):
        return [_result(col, rule, "pass", 0, Z_THRESHOLD, 0, total, "no non-null values this run")]

    history_means = past["mean_value"].dropna()
    if len(history_means) < MIN_HISTORY:
        return [_insufficient(col, rule, len(history_means), total)]

    centre = float(history_means.mean())
    spread = float(history_means.std(ddof=1))
    delta = float(mean_now) - centre
    if spread == 0:
        z = 0.0 if delta == 0 else float("inf")
    else:
        z = delta / spread
    shifted = abs(z) > Z_THRESHOLD
    return [_result(
        col, rule, "fail" if shifted else "pass", z if z != float("inf") else 999.0,
        Z_THRESHOLD, 0, total,
        f"mean {float(mean_now):,.2f} against a trailing mean of {centre:,.2f} "
        f"(sd {spread:,.2f}, z {z:+.2f})" if spread else
        f"mean {float(mean_now):,.2f} against a flat trailing mean of {centre:,.2f}",
    )]


# --------------------------------------------------------------------------- #
# Entry point - called once per pipeline run
# --------------------------------------------------------------------------- #
def run_drift(db: Database, run_id: str, checked_at: datetime) -> list[dict]:
    """Profile this run, compare it with history, persist the profile, and
    return drift results for the quality report."""
    current = profile_columns(db, run_id, checked_at)
    if current.empty:
        return []
    history = load_history(db, checked_at)
    results = evaluate_drift(current, history)
    db.write_frame(current, "ops", "column_profiles", truncate=False)
    failed = [r["check_name"] for r in results if r["status"] == "fail"]
    log.info("drift: %d rules, %d flagged%s", len(results), len(failed),
             (" - " + ", ".join(failed)) if failed else "")
    return results
