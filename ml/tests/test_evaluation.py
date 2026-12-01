"""Unit and protocol-isolation tests for LAB3-04 calibration and evaluation."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

import generate_data
import ml.evaluate as evaluate_mod
from ml.calibration import (
    apply_prediction_intervals,
    calibrate_stratified_residuals,
    evaluate_intervals,
    order_statistic_quantile,
)
from ml.config import (
    CALIBRATION_FILENAME,
    EVALUATION_SUMMARY_FILENAME,
    FEATURE_COLUMNS,
    MANIFEST_FILENAME,
    MODEL_COMPARISON_FILENAME,
    MODEL_MANIFEST_FILENAME,
    MODEL_SELECTION_FILENAME,
    OUTPUT_COLUMNS,
    SEED,
    TEST_PREDICTIONS_FILENAME,
    TUNING_RESULTS_FILENAME,
)
from ml.evaluate import (
    assign_train_popularity_segments,
    compute_day_block_bootstrap_ci,
    compute_lgbm_shap_analysis,
    generate_shared_bootstrap_indices,
    run_evaluation_pipeline,
)
from ml.metrics import evaluate_predictions
from ml.train import run_training_pipeline


def _build_four_split_fixture(prepared_dir: Path) -> Path:
    """Create a small 4-split prepared fixture (train, val_select, val_cal, test) in tmp_path."""
    prepared_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(SEED)
    start = date(2026, 8, 17)
    n_images = 15

    split_specs = (
        ("train", 0, 14),
        ("val_select", 14, 4),
        ("val_cal", 18, 4),
        ("test", 22, 4),
    )

    prepared_files: dict[str, dict[str, Any]] = {}
    for split_name, day_start, n_days in split_specs:
        rows = []
        for offset in range(n_days):
            cur = start + timedelta(days=day_start + offset)
            wd = cur.weekday()
            for img_id in range(1, n_images + 1):
                base_rate = 12.0 if img_id <= 2 else (2.0 if img_id <= 6 else 0.3)
                lag1 = int(rng.poisson(lam=base_rate))
                lag2 = int(rng.poisson(lam=base_rate))
                lag7 = int(rng.poisson(lam=base_rate))
                mean7 = round((lag1 + lag2 + lag7 + base_rate * 4.0) / 7.0, 9)
                target = max(0, int(rng.poisson(lam=max(0.1, 0.5 * lag1 + 0.5 * mean7))))
                rows.append((img_id, cur.isoformat(), lag1, lag2, lag7, mean7, wd, target))

        df = pd.DataFrame(rows, columns=list(OUTPUT_COLUMNS))
        filename = f"{split_name}.csv"
        path = prepared_dir / filename
        df.to_csv(path, index=False, lineterminator="\n")
        prepared_files[filename] = {
            "sha256": generate_data.sha256_file(path),
            "size_bytes": path.stat().st_size,
        }

    manifest = {
        "schema_version": "1.0",
        "seed": SEED,
        "feature_columns": list(FEATURE_COLUMNS),
        "target_column": "target_count",
        "prepared_files": prepared_files,
    }
    (prepared_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return prepared_dir


def test_order_statistic_quantile_exact_rank_no_interpolation() -> None:
    """Verify exact order statistic rank k = min(n, ceil(0.8 * (n + 1))) without interpolation."""
    # n = 5 -> ceil(0.8 * 6) = 5 -> 5th sorted residual = 10.0 (not interpolated 4.4)
    q5, k5 = order_statistic_quantile([10.0, 1.0, 0.0, 3.0, 2.0], nominal_coverage=0.80)
    assert k5 == 5
    assert q5 == 10.0

    # n = 10 -> ceil(0.8 * 11) = ceil(8.8) = 9 -> 9th sorted residual = 8.0
    q10, k10 = order_statistic_quantile(list(range(10)), nominal_coverage=0.80)
    assert k10 == 9
    assert q10 == 8.0

    # n = 4 -> ceil(0.8 * 5) = 4 -> 4th sorted residual
    q4, k4 = order_statistic_quantile([0.5, 1.5, 2.5, 3.5], nominal_coverage=0.80)
    assert k4 == 4
    assert q4 == 3.5


def test_calibration_empty_and_small_strata_fallbacks() -> None:
    """Verify deterministic S2 -> S1_union_S2 -> global_val_cal fallbacks including empty strata."""
    # Case A: S0 (40 rows), S1 (35 rows), S2 (5 rows < 30) -> S2 falls back to S1_union_S2
    y_pred_a = np.array([0.1] * 40 + [2.0] * 35 + [8.0] * 5)
    y_true_a = y_pred_a + np.array([0.2] * 40 + [1.0] * 35 + [4.0] * 5)
    cal_a = calibrate_stratified_residuals(y_true_a, y_pred_a, min_stratum_size=30)

    assert cal_a["strata"]["S0"]["effective_source"] == "S0"
    assert cal_a["strata"]["S0"]["fallback_applied"] is False
    assert cal_a["strata"]["S1"]["effective_source"] == "S1"
    assert cal_a["strata"]["S1"]["fallback_applied"] is False
    assert cal_a["strata"]["S2"]["raw_count"] == 5
    assert cal_a["strata"]["S2"]["effective_source"] == "S1_union_S2"
    assert cal_a["strata"]["S2"]["effective_count"] == 40
    assert cal_a["strata"]["S2"]["fallback_applied"] is True

    # Case B: S0 (40 rows), S1 (10 rows < 30), S2 (0 rows, empty!) -> S1 & S2 use global_val_cal
    y_pred_b = np.array([0.2] * 40 + [1.5] * 10)
    y_true_b = y_pred_b + np.array([0.5] * 40 + [3.0] * 10)
    cal_b = calibrate_stratified_residuals(y_true_b, y_pred_b, min_stratum_size=30)

    assert cal_b["strata"]["S0"]["effective_source"] == "S0"
    assert cal_b["strata"]["S1"]["effective_source"] == "global_val_cal"
    assert cal_b["strata"]["S1"]["fallback_applied"] is True
    assert cal_b["strata"]["S2"]["raw_count"] == 0
    assert cal_b["strata"]["S2"]["effective_source"] == "global_val_cal"
    assert cal_b["strata"]["S2"]["fallback_applied"] is True
    assert cal_b["strata"]["S2"]["quantile"] == cal_b["global_quantile"]


def test_interval_bounds_picp_mpiw_and_inclusive_boundaries() -> None:
    """Verify non-negative lower clipping, exact PICP/MPIW, and inclusive boundary coverage."""
    cal = {
        "strata": {
            "S0": {"quantile": 1.0},
            "S1": {"quantile": 2.0},
            "S2": {"quantile": 5.0},
        }
    }
    y_pred = np.array([0.2, 2.0, 6.0, 2.0])
    lower, upper = apply_prediction_intervals(y_pred, cal)

    # S0: max(0, 0.2 - 1.0) = 0.0, 0.2 + 1.0 = 1.2  (width 1.2)
    # S1: max(0, 2.0 - 2.0) = 0.0, 2.0 + 2.0 = 4.0  (width 4.0)
    # S2: max(0, 6.0 - 5.0) = 1.0, 6.0 + 5.0 = 11.0 (width 10.0)
    # S1: max(0, 2.0 - 2.0) = 0.0, 2.0 + 2.0 = 4.0  (width 4.0)
    assert np.allclose(lower, [0.0, 0.0, 1.0, 0.0])
    assert np.allclose(upper, [1.2, 4.0, 11.0, 4.0])

    # Place points exactly on lower (0.0), exactly on upper (4.0), inside (5.0), and outside (4.1).
    y_true = np.array([0.0, 4.0, 5.0, 4.1])
    res = evaluate_intervals(y_true, y_pred, lower, upper)

    assert res["picp"] == pytest.approx(0.75, abs=1e-12)
    assert res["picp_pct"] == pytest.approx(75.0, abs=1e-12)
    expected_mpiw = (1.2 + 4.0 + 10.0 + 4.0) / 4.0
    assert res["mpiw"] == pytest.approx(expected_mpiw, abs=1e-12)


def test_day_block_bootstrap_exact_global_aggregation_and_reproducibility() -> None:
    """Verify date-block bootstrap matches exact global RMSE/WAPE recomputation and seed determinism."""
    dates = np.array(
        ["2026-10-19", "2026-10-19", "2026-10-20", "2026-10-20", "2026-10-21", "2026-10-21"]
    )
    y_true = np.array([0.0, 0.0, 10.0, 2.0, 0.0, 1.0])
    y_pred = np.array([0.5, 0.0, 5.0, 2.0, 1.0, 0.0])

    idx1 = generate_shared_bootstrap_indices(3, n_resamples=40, seed=SEED)
    idx2 = generate_shared_bootstrap_indices(3, n_resamples=40, seed=SEED)
    assert np.array_equal(idx1, idx2)

    ci = compute_day_block_bootstrap_ci(dates, y_true, y_pred, idx1, ci_level=0.95)

    # Brute-force reference recomputation on concatenated date blocks
    unique_dates = ["2026-10-19", "2026-10-20", "2026-10-21"]
    maes, rmses, wapes = [], [], []
    for row_idx in idx1:
        yt_b = np.concatenate([y_true[dates == unique_dates[d]] for d in row_idx])
        yp_b = np.concatenate([y_pred[dates == unique_dates[d]] for d in row_idx])
        m = evaluate_predictions(yt_b, yp_b, apply_postprocess=False)
        maes.append(m["mae"])
        rmses.append(m["rmse"])
        if m["wape"] is not None:
            wapes.append(m["wape"])

    assert ci["mae"]["ci_low"] == pytest.approx(np.percentile(maes, 2.5), abs=1e-12)
    assert ci["mae"]["ci_high"] == pytest.approx(np.percentile(maes, 97.5), abs=1e-12)
    assert ci["rmse"]["ci_low"] == pytest.approx(np.percentile(rmses, 2.5), abs=1e-12)
    assert ci["rmse"]["ci_high"] == pytest.approx(np.percentile(rmses, 97.5), abs=1e-12)
    assert ci["valid_wape_resamples"] == len(wapes)
    if wapes:
        assert ci["wape"]["ci_low"] == pytest.approx(np.percentile(wapes, 2.5), abs=1e-12)
        assert ci["wape"]["ci_high"] == pytest.approx(np.percentile(wapes, 97.5), abs=1e-12)


def test_top_10_popularity_defined_strictly_by_train() -> None:
    """Top-10 images must be ranked solely by TRAIN total demand with deterministic tie-breaking."""
    # Images 1..12 with deterministic totals; tie at total=50 between images 10 and 11 -> 10 wins
    rows = []
    totals_map = {
        1: 500,
        2: 400,
        3: 300,
        4: 200,
        5: 150,
        6: 120,
        7: 100,
        8: 80,
        9: 60,
        10: 50,
        11: 50,
        12: 5,
    }
    for img_id, total in totals_map.items():
        rows.append((img_id, "2026-08-17", total))
    train_df = pd.DataFrame(rows, columns=["image_id", "date", "target_count"])

    seg_map, top10, meta = assign_train_popularity_segments(train_df)
    assert top10 == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert seg_map[10] == "top_10_hot"
    assert seg_map[11] == "medium_high"
    assert seg_map[12] == "very_low_tail"
    assert meta["source_split"] == "train"


def test_end_to_end_evaluation_freezes_models_isolates_calibration_and_checks_shap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calibration finishes before TEST is loaded; SHAP is additive; frozen artifacts stay untouched."""
    prep_dir = _build_four_split_fixture(tmp_path / "prepared")
    art_dir = tmp_path / "artifacts"

    mini_p = ({"config_id": "poisson_01", "alpha": 1e-2, "numeric_transform": "log1p", "max_iter": 200},)
    mini_rf = (
        {
            "config_id": "rf_01",
            "n_estimators": 20,
            "max_depth": 6,
            "min_samples_leaf": 3,
            "max_features": "sqrt",
        },
    )
    mini_lgbm = (
        {
            "config_id": "lgbm_01",
            "objective": "regression_l1",
            "num_leaves": 15,
            "min_child_samples": 10,
            "learning_rate": 0.1,
            "n_estimators": 40,
            "early_stopping_rounds": 15,
        },
    )
    run_training_pipeline(
        prepared_dir=prep_dir,
        artifacts_dir=art_dir,
        poisson_grid=mini_p,
        rf_grid=mini_rf,
        lgbm_grid=mini_lgbm,
        seed=SEED,
    )

    frozen_files = [
        art_dir / "models/poisson_best.joblib",
        art_dir / "models/random_forest_best.joblib",
        art_dir / "models/lightgbm_best.joblib",
        art_dir / MODEL_MANIFEST_FILENAME,
        art_dir / MODEL_SELECTION_FILENAME,
        art_dir / TUNING_RESULTS_FILENAME,
        prep_dir / "train.csv",
        prep_dir / "val_select.csv",
        prep_dir / "val_cal.csv",
        prep_dir / "test.csv",
        prep_dir / MANIFEST_FILENAME,
    ]
    hashes_before = {p.name: generate_data.sha256_file(p) for p in frozen_files}

    # Spy on _load_verified_split & calibrate_stratified_residuals to prove calibration.json
    # is written BEFORE TEST is loaded and NEVER recalibrated/overwritten after TEST is opened!
    real_loader = evaluate_mod._load_verified_split
    real_calibrator = evaluate_mod.calibrate_stratified_residuals
    calibration_existed_before_test = False
    calibration_sha_before_test: str | None = None
    test_loaded = False
    recalibrated_after_test = False

    def spy_loader(p_dir: Path, d_manifest: dict[str, Any], split_name: str) -> tuple[pd.DataFrame, str]:
        nonlocal calibration_existed_before_test, calibration_sha_before_test, test_loaded
        if split_name == "test":
            cal_path = art_dir / CALIBRATION_FILENAME
            calibration_existed_before_test = cal_path.is_file()
            if calibration_existed_before_test:
                calibration_sha_before_test = generate_data.sha256_file(cal_path)
            test_loaded = True
        return real_loader(p_dir, d_manifest, split_name)

    def spy_calibrator(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal recalibrated_after_test
        if test_loaded:
            recalibrated_after_test = True
        return real_calibrator(*args, **kwargs)

    monkeypatch.setattr(evaluate_mod, "_load_verified_split", spy_loader)
    monkeypatch.setattr(evaluate_mod, "calibrate_stratified_residuals", spy_calibrator)

    summary = run_evaluation_pipeline(
        prepared_dir=prep_dir,
        artifacts_dir=art_dir,
        generate_plots=False,
        seed=SEED,
    )

    assert calibration_existed_before_test is True
    assert recalibrated_after_test is False
    assert (art_dir / CALIBRATION_FILENAME).is_file()
    assert generate_data.sha256_file(art_dir / CALIBRATION_FILENAME) == calibration_sha_before_test
    assert (art_dir / EVALUATION_SUMMARY_FILENAME).is_file()
    assert (art_dir / MODEL_COMPARISON_FILENAME).is_file()
    assert (art_dir / TEST_PREDICTIONS_FILENAME).is_file()
    assert "train_time_threshold_sec" in summary["nfr07_check"]
    assert "batch_1000_threshold_sec" in summary["nfr07_check"]

    # SHAP additivity verified strictly against raw predictions before clipping
    assert summary["shap_analysis"]["additivity_check"]["passed_within_1e_5"] is True
    assert summary["shap_analysis"]["additivity_check"]["max_abs_error_vs_raw_prediction"] < 1e-5

    # Every single frozen file from LAB3-02 and LAB3-03 remains byte-identical!
    hashes_after = {p.name: generate_data.sha256_file(p) for p in frozen_files}
    assert hashes_after == hashes_before
