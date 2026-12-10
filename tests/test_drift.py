"""Drift detection - the comparison rules, and the profiling against a real build.

The rules are tested against synthetic run histories so each one can be pushed
across its threshold deliberately. A drift rule that has never been seen to fire
is not evidence that it works.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pandas as pd

from etl.quality import drift
from etl.quality.drift import PROFILE_COLUMNS, ProfiledColumn

STATUS = ProfiledColumn("silver", "orders", "status", "category")
AMOUNT = ProfiledColumn("silver", "payments", "amount", "numeric")
START = datetime(2026, 11, 1, 6, 0, 0)


def _run(i: int) -> str:
    return f"run-{i:03d}"


def _cat_profile(i: int, counts: dict[str, int], col: ProfiledColumn = STATUS) -> pd.DataFrame:
    stamp = START + timedelta(days=i)
    rows = [{
        "run_id": _run(i), "checked_at": stamp, "layer": col.layer,
        "table_name": col.table, "column_name": col.column, "profile_kind": "category",
        "category_value": value, "row_count": count, "distinct_count": len(counts),
        "mean_value": None, "stddev_value": None,
    } for value, count in counts.items()]
    return pd.DataFrame(rows, columns=PROFILE_COLUMNS)


def _num_profile(i: int, mean: float, col: ProfiledColumn = AMOUNT) -> pd.DataFrame:
    stamp = START + timedelta(days=i)
    rows = [{
        "run_id": _run(i), "checked_at": stamp, "layer": col.layer,
        "table_name": col.table, "column_name": col.column, "profile_kind": "numeric",
        "category_value": "*", "row_count": 1000, "distinct_count": None,
        "mean_value": mean, "stddev_value": 1.0,
    }]
    return pd.DataFrame(rows, columns=PROFILE_COLUMNS)


def _history(frames: list[pd.DataFrame]) -> pd.DataFrame:
    return pd.concat(frames, ignore_index=True)


def _by_rule(results: list[dict], rule: str) -> dict:
    matches = [r for r in results if r["check_name"].endswith(rule)]
    assert len(matches) == 1, f"expected one {rule!r} result, got {len(matches)}"
    return matches[0]


STABLE_STATUS = {"Completed": 800, "Cancelled": 100, "Returned": 50, "Pending": 50}
STABLE_MEANS = [98, 101, 99, 102, 100, 97, 103, 100, 99, 101]


# --------------------------------------------------------------------------- #
# Category rules
# --------------------------------------------------------------------------- #
def test_a_category_that_has_disappeared_is_flagged():
    history = _history([_cat_profile(i, STABLE_STATUS) for i in range(10)])
    current = _cat_profile(10, {"Completed": 900, "Cancelled": 100, "Pending": 50})

    result = _by_rule(drift.evaluate_drift(current, history, [STATUS]),
                      "category disappearing")

    assert result["status"] == "fail"
    assert "Returned" in result["details"]
    assert result["failed_rows"] == 1


def test_all_categories_present_passes_the_disappearance_rule():
    history = _history([_cat_profile(i, STABLE_STATUS) for i in range(10)])
    current = _cat_profile(10, STABLE_STATUS)

    result = _by_rule(drift.evaluate_drift(current, history, [STATUS]),
                      "category disappearing")

    assert result["status"] == "pass"


def test_doubling_the_distinct_count_is_flagged():
    history = _history([_cat_profile(i, STABLE_STATUS) for i in range(10)])  # 4 values
    eight = {f"Status{n}": 100 for n in range(8)}
    current = _cat_profile(10, eight)

    result = _by_rule(drift.evaluate_drift(current, history, [STATUS]),
                      "cardinality doubling")

    assert result["status"] == "fail"
    assert result["observed_value"] == 2.0


def test_a_rise_short_of_doubling_is_not_flagged():
    history = _history([_cat_profile(i, STABLE_STATUS) for i in range(10)])  # 4 values
    seven = {f"Status{n}": 100 for n in range(7)}  # 1.75x
    current = _cat_profile(10, seven)

    result = _by_rule(drift.evaluate_drift(current, history, [STATUS]),
                      "cardinality doubling")

    assert result["status"] == "pass"


# --------------------------------------------------------------------------- #
# Numeric distribution rule
# --------------------------------------------------------------------------- #
def test_a_mean_within_three_standard_deviations_passes():
    history = _history([_num_profile(i, m) for i, m in enumerate(STABLE_MEANS)])
    current = _num_profile(10, 100.0)

    result = _by_rule(drift.evaluate_drift(current, history, [AMOUNT]),
                      "distribution shift")

    assert result["status"] == "pass"


def test_a_mean_far_outside_the_history_is_flagged():
    history = _history([_num_profile(i, m) for i, m in enumerate(STABLE_MEANS)])
    current = _num_profile(10, 120.0)

    result = _by_rule(drift.evaluate_drift(current, history, [AMOUNT]),
                      "distribution shift")

    assert result["status"] == "fail"
    assert abs(result["observed_value"]) > 3


def test_a_flat_history_flags_any_move_at_all():
    history = _history([_num_profile(i, 100.0) for i in range(10)])
    current = _num_profile(10, 101.0)

    result = _by_rule(drift.evaluate_drift(current, history, [AMOUNT]),
                      "distribution shift")

    assert result["status"] == "fail"


# --------------------------------------------------------------------------- #
# Guard rails
# --------------------------------------------------------------------------- #
def test_too_little_history_never_fires():
    history = _history([_cat_profile(i, STABLE_STATUS) for i in range(3)])
    current = _cat_profile(10, {"Completed": 1})  # would otherwise disappear everything

    results = drift.evaluate_drift(current, history, [STATUS])

    assert results and all(r["status"] == "pass" for r in results)
    assert all("insufficient history" in r["details"] for r in results)


def test_drift_results_are_warnings_in_the_quality_result_shape():
    history = _history([_cat_profile(i, STABLE_STATUS) for i in range(10)])
    current = _cat_profile(10, {"Completed": 1})

    results = drift.evaluate_drift(current, history, [STATUS])

    for result in results:
        assert result["severity"] == "warning"
        assert result["dimension"] == "consistency"
        assert set(result) >= {"layer", "table_name", "check_name", "status",
                               "observed_value", "threshold_value", "details"}


# --------------------------------------------------------------------------- #
# Against a real build
# --------------------------------------------------------------------------- #
def test_profiling_the_built_warehouse_matches_the_source_tables(db):
    checked_at = datetime.now()
    profile = drift.profile_columns(db, f"drift-{uuid.uuid4().hex[:8]}", checked_at)

    assert not profile.empty
    status_rows = profile[(profile.table_name == "orders") & (profile.column_name == "status")]
    expected = db.query("SELECT DISTINCT status FROM silver.orders")
    assert set(status_rows["category_value"]) == set(expected["status"])
    assert status_rows["row_count"].sum() == db.row_count("silver", "orders")

    amount = profile[profile.column_name == "amount"]
    assert len(amount) == 1
    assert amount["mean_value"].iloc[0] > 0


def test_run_drift_persists_profiles_and_reports_in_the_result_shape(db):
    run_id = f"drift-{uuid.uuid4().hex[:8]}"
    checked_at = datetime.now()

    results = drift.run_drift(db, run_id, checked_at)

    persisted = db.query(
        f"SELECT DISTINCT column_name FROM ops.column_profiles WHERE run_id = '{run_id}'"
    )
    assert set(persisted["column_name"]) == {c.column for c in drift.PROFILED_COLUMNS}
    assert results
    assert all(r["severity"] == "warning" for r in results)
