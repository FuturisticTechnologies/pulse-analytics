"""Churn model validation (PULA-126): the checks themselves, then the real model."""
from __future__ import annotations

import numpy as np
import pandas as pd

from analytics.customer import churn, churn_validation as cv


def _synthetic(n: int = 600, signal: float = 2.0, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    frame = pd.DataFrame({name: rng.normal(size=n) for name in churn.FEATURE_NAMES})
    p = 1 / (1 + np.exp(-signal * frame["recency_days"]))
    frame["churned"] = (rng.random(n) < p).astype(int)
    return frame


def test_calibration_is_small_for_perfectly_calibrated_scores():
    rng = np.random.default_rng(1)
    p = rng.random(5000)
    y = (rng.random(5000) < p).astype(float)
    assert cv.expected_calibration_error(cv.calibration_table(y, p)) < 0.05


def test_calibration_flags_overconfident_scores():
    rng = np.random.default_rng(2)
    y = (rng.random(2000) < 0.3).astype(float)
    p = np.full(2000, 0.9) + rng.random(2000) * 0.01
    assert cv.expected_calibration_error(cv.calibration_table(y, p)) > 0.4


def test_lift_is_high_when_ranking_is_perfect():
    y = np.array([1.0] * 10 + [0.0] * 90)
    assert cv.top_decile_lift(y, y.copy()) == 10.0


def test_validation_passes_on_a_real_signal_and_fails_without_one():
    good = cv.validate(_synthetic(signal=2.0))
    assert good["passed"], good["checks"]
    noise = cv.validate(_synthetic(signal=0.0, seed=3))
    assert not noise["passed"]


def test_shuffled_labels_collapse_to_chance():
    assert cv.leakage_check(_synthetic(signal=3.0)) < 0.6


def test_folds_cover_every_row_once():
    folds = cv._folds(103, 5, seed=1)
    assert sorted(np.concatenate(folds).tolist()) == list(range(103))


def test_validation_runs_against_the_real_warehouse(db):
    result = cv.validate()
    assert set(result["checks"]["check"]) >= {"cv_auc_above_floor", "calibration_error"}
    assert 0 <= result["summary"]["brier_score"] <= 1
