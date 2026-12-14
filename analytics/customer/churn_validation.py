"""Churn model validation (PULA-126).

A single holdout AUC says the model ranks well on one random split. It does not
say the number is stable, calibrated, better than a trivial rule, or free of
leakage. This module answers those questions and returns a pass/fail verdict
per check:

* **cross-validation** - k-fold AUC; the spread shows how much one split flatters.
* **baseline** - the model must beat "sort by recency", the rule a retention
  team would use without any model.
* **calibration** - predicted probabilities must match observed churn rates
  (Brier score, expected calibration error, per-bin table), because
  ``revenue_at_risk`` multiplies by the probability itself.
* **lift** - top-decile churn rate versus the base rate.
* **leakage guard** - refit on shuffled labels; AUC must collapse to ~0.5.

    python -m analytics.customer.churn_validation
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

from analytics.common.modelling import fit_logistic, predict_logistic, roc_auc, standardise
from analytics.customer import churn
from pulse.logging_utils import banner, get_logger

log = get_logger("analytics.churn_validation")

MIN_CV_AUC = 0.60
MAX_CV_STD = 0.10
MIN_LIFT_TOP_DECILE = 1.2
MAX_ECE = 0.10
LEAKAGE_AUC_CEILING = 0.60
BASELINE_TOLERANCE = 0.01   # extra features may cost a hair of AUC to noise


def _fit_predict(train: pd.DataFrame, test: pd.DataFrame, features: list[str]) -> np.ndarray:
    scaled, mean, std = standardise(train[features].to_numpy(dtype=float))
    weights = fit_logistic(scaled, train["churned"].to_numpy(dtype=float))
    test_scaled = (test[features].to_numpy(dtype=float) - mean) / std
    return predict_logistic(weights, test_scaled)


def _folds(n: int, k: int, seed: int) -> list[np.ndarray]:
    return np.array_split(np.random.default_rng(seed).permutation(n), k)


def cross_validate(snapshot: pd.DataFrame, k: int = 5, seed: int = 42,
                   features: list[str] | None = None) -> pd.DataFrame:
    """Per-fold AUC; out-of-fold predictions are in ``result.attrs['oof']``.

    Folds where train or test has a single class are skipped (AUC undefined).
    """
    features = features or churn.FEATURE_NAMES
    snapshot = snapshot.reset_index(drop=True)
    oof = np.full(len(snapshot), np.nan)
    rows = []
    for number, idx in enumerate(_folds(len(snapshot), k, seed), start=1):
        test = snapshot.iloc[idx]
        train = snapshot.drop(index=snapshot.index[idx])
        if train["churned"].nunique() < 2 or test["churned"].nunique() < 2:
            continue
        pred = _fit_predict(train, test, features)
        oof[idx] = pred
        rows.append({"fold": number, "rows": len(test),
                     "auc": roc_auc(test["churned"].to_numpy(), pred)})
    result = pd.DataFrame(rows, columns=["fold", "rows", "auc"])
    result.attrs["oof"] = oof
    return result


def calibration_table(target: np.ndarray, predicted: np.ndarray, bins: int = 5) -> pd.DataFrame:
    frame = pd.DataFrame({"y": target, "p": predicted}).dropna()
    frame["bin"] = pd.qcut(frame["p"].rank(method="first"), bins, labels=False)
    table = frame.groupby("bin").agg(customers=("y", "size"),
                                     avg_predicted=("p", "mean"),
                                     observed_rate=("y", "mean")).reset_index()
    table["abs_gap"] = (table["avg_predicted"] - table["observed_rate"]).abs()
    return table.round(4)


def expected_calibration_error(table: pd.DataFrame) -> float:
    return float(np.average(table["abs_gap"], weights=table["customers"]))


def brier_score(target: np.ndarray, predicted: np.ndarray) -> float:
    mask = ~np.isnan(predicted)
    return float(np.mean((predicted[mask] - target[mask]) ** 2))


def top_decile_lift(target: np.ndarray, predicted: np.ndarray) -> float:
    mask = ~np.isnan(predicted)
    target, predicted = target[mask], predicted[mask]
    base = target.mean() if len(target) else 0.0
    if base == 0 or len(target) < 10:
        return 0.0
    top = np.argsort(-predicted)[: max(1, len(target) // 10)]
    return float(target[top].mean() / base)


def leakage_check(snapshot: pd.DataFrame, k: int = 5, seed: int = 7) -> float:
    """Mean CV AUC after shuffling labels. Should sit near 0.5."""
    shuffled = snapshot.copy()
    shuffled["churned"] = np.random.default_rng(seed).permutation(shuffled["churned"].to_numpy())
    folds = cross_validate(shuffled, k=k, seed=seed)
    return float(folds["auc"].mean()) if len(folds) else 0.5


def validate(snapshot: pd.DataFrame | None = None, k: int = 5, seed: int = 42) -> dict:
    snapshot = churn.build_training_snapshot() if snapshot is None else snapshot
    snapshot = snapshot.reset_index(drop=True)
    if snapshot["churned"].nunique() < 2:
        raise ValueError("every customer has the same outcome - cannot validate")
    target = snapshot["churned"].to_numpy(dtype=float)

    folds = cross_validate(snapshot, k=k, seed=seed)
    if folds.empty:
        raise ValueError("no usable cross-validation folds - dataset too small")
    oof = folds.attrs["oof"]

    baseline_folds = cross_validate(snapshot, k=k, seed=seed, features=["recency_days"])
    table = calibration_table(target, oof)
    ece = expected_calibration_error(table)
    lift = top_decile_lift(target, oof)
    shuffled_auc = leakage_check(snapshot, k=k)
    cv_mean, cv_std = float(folds["auc"].mean()), float(folds["auc"].std(ddof=0))
    baseline_auc = float(baseline_folds["auc"].mean()) if len(baseline_folds) else 0.5

    checks = pd.DataFrame([
        {"check": "cv_auc_above_floor", "value": round(cv_mean, 4),
         "threshold": f">= {MIN_CV_AUC}", "passed": cv_mean >= MIN_CV_AUC},
        {"check": "cv_auc_stable", "value": round(cv_std, 4),
         "threshold": f"<= {MAX_CV_STD}", "passed": cv_std <= MAX_CV_STD},
        {"check": "beats_recency_baseline", "value": round(cv_mean - baseline_auc, 4),
         "threshold": f">= -{BASELINE_TOLERANCE}",
         "passed": cv_mean - baseline_auc >= -BASELINE_TOLERANCE},
        {"check": "top_decile_lift", "value": round(lift, 3),
         "threshold": f">= {MIN_LIFT_TOP_DECILE}", "passed": lift >= MIN_LIFT_TOP_DECILE},
        {"check": "calibration_error", "value": round(ece, 4),
         "threshold": f"<= {MAX_ECE}", "passed": ece <= MAX_ECE},
        {"check": "shuffled_label_auc", "value": round(shuffled_auc, 4),
         "threshold": f"<= {LEAKAGE_AUC_CEILING}", "passed": shuffled_auc <= LEAKAGE_AUC_CEILING},
    ])
    log.info("churn validation: cv AUC %.3f +/- %.3f, baseline %.3f, lift %.2f, ECE %.3f",
             cv_mean, cv_std, baseline_auc, lift, ece)
    return {
        "folds": folds, "calibration": table, "checks": checks,
        "summary": {"cv_auc_mean": round(cv_mean, 4), "cv_auc_std": round(cv_std, 4),
                    "baseline_auc": round(baseline_auc, 4),
                    "brier_score": round(brier_score(target, oof), 4),
                    "top_decile_lift": round(lift, 3), "ece": round(ece, 4),
                    "shuffled_label_auc": round(shuffled_auc, 4)},
        "passed": bool(checks["passed"].all()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate the churn model")
    parser.add_argument("--folds", type=int, default=5)
    args = parser.parse_args(argv)

    print(banner("PulseAnalytics - churn model validation"))
    result = validate(k=args.folds)
    print("\nCross-validation folds")
    print(result["folds"].to_string(index=False))
    print("\nCalibration (predicted vs observed churn)")
    print(result["calibration"].to_string(index=False))
    print("\nChecks")
    print(result["checks"].to_string(index=False))
    print("\nVERDICT:", "PASS" if result["passed"] else "FAIL")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
