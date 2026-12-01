"""Automated unit and integration tests for LAB3-03 model training & tuning."""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
import pytest

import generate_data
from ml.config import (
    FEATURE_COLUMNS,
    MANIFEST_FILENAME,
    MODEL_MANIFEST_FILENAME,
    MODEL_SELECTION_FILENAME,
    NUMERIC_FEATURE_COLUMNS,
    OUTPUT_COLUMNS,
    SEED,
    TUNING_RESULTS_FILENAME,
)
from ml.metrics import (
    compute_mae,
    compute_rmse,
    compute_wape,
    evaluate_predictions,
    postprocess_predictions,
    relative_improvement_pct,
)
from ml.train import (
    LIGHTGBM_GRID,
    POISSON_GRID,
    RANDOM_FOREST_GRID,
    build_poisson_pipeline,
    extract_features_and_target,
    load_verified_model,
    predict_baseline,
    run_training_pipeline,
    select_best_entry,
)

MINI_POISSON_GRID: tuple[dict[str, Any], ...] = (
    {"config_id": "poisson_01", "alpha": 1e-2, "numeric_transform": "raw", "max_iter": 300},
    {"config_id": "poisson_02", "alpha": 1e-2, "numeric_transform": "log1p", "max_iter": 300},
)
MINI_RF_GRID: tuple[dict[str, Any], ...] = (
    {
        "config_id": "rf_01",
        "n_estimators": 20,
        "max_depth": 6,
        "min_samples_leaf": 3,
        "max_features": "sqrt",
    },
    {
        "config_id": "rf_02",
        "n_estimators": 20,
        "max_depth": 10,
        "min_samples_leaf": 3,
        "max_features": 1.0,
    },
)
MINI_LGBM_GRID: tuple[dict[str, Any], ...] = (
    {
        "config_id": "lgbm_01",
        "objective": "regression",
        "num_leaves": 15,
        "min_child_samples": 10,
        "learning_rate": 0.1,
        "n_estimators": 60,
        "early_stopping_rounds": 15,
    },
    {
        "config_id": "lgbm_02",
        "objective": "poisson",
        "num_leaves": 15,
        "min_child_samples": 10,
        "learning_rate": 0.1,
        "n_estimators": 60,
        "early_stopping_rounds": 15,
    },
)


def _create_prepared_fixture(
    prepared_dir: Path,
    *,
    n_train_days: int = 20,
    n_val_days: int = 5,
    n_images: int = 12,
    baseline_wins_mode: bool = False,
    val_shift: float = 0.0,
    create_forbidden_splits: bool = False,
) -> Path:
    """Create a fast synthetic prepared directory with train.csv, val_select.csv, and manifest."""
    prepared_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(SEED)
    start = date(2026, 8, 17)

    def make_split(day_start: int, n_days: int, *, is_val: bool) -> pd.DataFrame:
        rows = []
        for offset in range(n_days):
            cur = start + timedelta(days=day_start + offset)
            wd = cur.weekday()
            for img_id in range(1, n_images + 1):
                lag1 = int(rng.poisson(lam=2.0 + (img_id % 4)))
                lag2 = int(rng.poisson(lam=2.0 + (img_id % 4)))
                lag7 = int(rng.poisson(lam=2.0 + (img_id % 4)))
                if is_val and val_shift > 0:
                    lag1 += int(val_shift)
                    lag2 += int(val_shift)
                    lag7 += int(val_shift)
                mean7 = round((lag1 + lag2 + lag7 + 4.0) / 7.0, 9)
                if baseline_wins_mode:
                    if is_val:
                        # Persistence lag1 is exact on val_select, whereas train had noisy inverted signal.
                        target = lag1
                    else:
                        target = max(0, int(round(10.0 - 0.5 * lag1 + (wd % 2))))
                else:
                    expected = 0.4 * lag1 + 0.2 * lag2 + 0.3 * lag7 + 0.5 * mean7 + (0.5 if wd < 5 else 0.1)
                    target = max(0, int(round(expected)))
                rows.append((img_id, cur.isoformat(), lag1, lag2, lag7, mean7, wd, target))
        return pd.DataFrame(rows, columns=list(OUTPUT_COLUMNS))

    train_df = make_split(0, n_train_days, is_val=False)
    val_df = make_split(n_train_days, n_val_days, is_val=True)

    train_path = prepared_dir / "train.csv"
    val_path = prepared_dir / "val_select.csv"
    train_df.to_csv(train_path, index=False, lineterminator="\n")
    val_df.to_csv(val_path, index=False, lineterminator="\n")

    prepared_files: dict[str, dict[str, Any]] = {
        "train.csv": {
            "sha256": generate_data.sha256_file(train_path),
            "size_bytes": train_path.stat().st_size,
        },
        "val_select.csv": {
            "sha256": generate_data.sha256_file(val_path),
            "size_bytes": val_path.stat().st_size,
        },
    }

    if create_forbidden_splits:
        # Write intentionally malformed/corrupt CSV content; train.py must never read them.
        for name in ("val_cal.csv", "test.csv"):
            p = prepared_dir / name
            p.write_text("CORRUPT_DO_NOT_READ\n!!!\n", encoding="utf-8", newline="\n")
            prepared_files[name] = {
                "sha256": generate_data.sha256_file(p),
                "size_bytes": p.stat().st_size,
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


def test_metrics_known_values_without_rounding() -> None:
    """Verify exact MAE, RMSE, and WAPE (%) formulas without rounding predictions."""
    y_true = np.array([0.0, 2.0, 5.0, 3.0])
    y_pred = np.array([0.5, 1.5, 4.0, 5.0])  # abs errors: [0.5, 0.5, 1.0, 2.0]

    expected_mae = (0.5 + 0.5 + 1.0 + 2.0) / 4.0  # 1.0
    expected_rmse = math.sqrt((0.25 + 0.25 + 1.0 + 4.0) / 4.0)  # sqrt(1.375)
    expected_wape = (4.0 / 10.0) * 100.0  # 40.0%

    assert compute_mae(y_true, y_pred) == pytest.approx(expected_mae, rel=0.0, abs=1e-12)
    assert compute_rmse(y_true, y_pred) == pytest.approx(expected_rmse, rel=0.0, abs=1e-12)
    assert compute_wape(y_true, y_pred) == pytest.approx(expected_wape, rel=0.0, abs=1e-12)

    combined = evaluate_predictions(y_true, y_pred)
    assert combined["mae"] == pytest.approx(expected_mae, abs=1e-12)
    assert combined["rmse"] == pytest.approx(expected_rmse, abs=1e-12)
    assert combined["wape"] == pytest.approx(expected_wape, abs=1e-12)

    # Non-rounded float predictions (0.4 vs 0.0) must produce different MAE than rounded.
    assert compute_mae([0.0, 1.0], [0.4, 0.6]) == pytest.approx(0.4, abs=1e-12)
    assert relative_improvement_pct(1.0, 0.85) == pytest.approx(15.0, abs=1e-12)
    assert relative_improvement_pct(1.0, 1.10) == pytest.approx(-10.0, abs=1e-12)


def test_wape_zero_denominator_returns_none() -> None:
    """WAPE with all-zero targets must return None rather than fabricating a number."""
    y_true = np.array([0.0, 0.0, 0.0])
    y_pred = np.array([0.0, 0.2, 1.5])
    assert compute_wape(y_true, y_pred) is None
    metrics = evaluate_predictions(y_true, y_pred)
    assert metrics["wape"] is None
    assert metrics["mae"] == pytest.approx(1.7 / 3.0, abs=1e-12)


def test_postprocess_non_negativity_and_finiteness() -> None:
    """Negative raw outputs are clipped to 0.0; NaN and Inf are rejected."""
    clipped = postprocess_predictions([-3.2, -0.0001, 0.0, 2.75])
    assert np.array_equal(clipped, np.array([0.0, 0.0, 0.0, 2.75]))

    with pytest.raises(ValueError, match="NaN or infinite"):
        postprocess_predictions([1.0, float("nan"), 2.0])
    with pytest.raises(ValueError, match="NaN or infinite"):
        postprocess_predictions([1.0, float("inf")])


def test_baseline_equals_lag1_and_feature_contract() -> None:
    """Baseline prediction must equal lag1 and X must strictly follow FEATURE_COLUMNS."""
    df = pd.DataFrame(
        {
            "image_id": [101, 202, 303],
            "date": ["2026-10-05", "2026-10-05", "2026-10-06"],
            "weekday": [0, 0, 1],
            "mean7": [1.5, 0.0, 4.2],
            "lag7": [2, 0, 5],
            "lag2": [1, 0, 3],
            "lag1": [0, 7, 12],
            "target_count": [1, 6, 10],
        }
    )
    X, y = extract_features_and_target(df)

    assert list(X.columns) == list(FEATURE_COLUMNS)
    assert "image_id" not in X.columns
    assert "date" not in X.columns
    assert "target_count" not in X.columns
    assert np.array_equal(y, np.array([1.0, 6.0, 10.0]))

    base_pred = predict_baseline(X)
    assert np.array_equal(base_pred, np.array([0.0, 7.0, 12.0]))


def test_approved_grid_sizes() -> None:
    """Verify the approved 26-configuration starter grid counts."""
    assert len(POISSON_GRID) == 6
    assert len(RANDOM_FOREST_GRID) == 8
    assert len(LIGHTGBM_GRID) == 12
    assert len(POISSON_GRID) + len(RANDOM_FOREST_GRID) + len(LIGHTGBM_GRID) == 26


def test_transformers_fit_only_on_train_not_validation(tmp_path: Path) -> None:
    """Poisson StandardScaler statistics must match X_train alone, ignoring huge X_val shift."""
    prep_dir = _create_prepared_fixture(tmp_path / "prep", val_shift=500.0)
    train_df = pd.read_csv(prep_dir / "train.csv")
    val_df = pd.read_csv(prep_dir / "val_select.csv")
    X_train, y_train = extract_features_and_target(train_df)
    X_val, _ = extract_features_and_target(val_df)

    pipe = build_poisson_pipeline(alpha=1e-2, numeric_transform="log1p")
    pipe.fit(X_train, y_train)

    scaler = pipe.named_steps["preprocessor"].named_transformers_["numeric"].named_steps["scaler"]
    expected_mean = np.log1p(X_train.loc[:, list(NUMERIC_FEATURE_COLUMNS)].to_numpy(dtype=np.float64)).mean(
        axis=0
    )
    combined_mean = np.log1p(
        pd.concat([X_train, X_val]).loc[:, list(NUMERIC_FEATURE_COLUMNS)].to_numpy(dtype=np.float64)
    ).mean(axis=0)

    assert np.allclose(scaler.mean_, expected_mean, rtol=0.0, atol=1e-12)
    assert not np.allclose(scaler.mean_, combined_mean, rtol=0.0, atol=1e-2)


def test_val_cal_and_test_are_never_accessed_during_training(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Training must succeed without val_cal.csv/test.csv and must never open them."""
    # Case 1: val_cal.csv and test.csv do not even exist on disk.
    prep_absent = _create_prepared_fixture(tmp_path / "prep_absent", create_forbidden_splits=False)
    assert not (prep_absent / "val_cal.csv").exists()
    assert not (prep_absent / "test.csv").exists()

    # Case 2: val_cal.csv and test.csv exist with corrupt data AND read_csv guard rejects them.
    prep_corrupt = _create_prepared_fixture(tmp_path / "prep_corrupt", create_forbidden_splits=True)
    real_read_csv = pd.read_csv

    def guarded_read_csv(filepath_or_buffer: Any, *args: Any, **kwargs: Any) -> pd.DataFrame:
        file_name = Path(str(filepath_or_buffer)).name
        if file_name in {"val_cal.csv", "test.csv"}:
            raise AssertionError(f"Forbidden split accessed during training: {filepath_or_buffer}")
        return real_read_csv(filepath_or_buffer, *args, **kwargs)

    monkeypatch.setattr(pd, "read_csv", guarded_read_csv)

    for idx, prep_dir in enumerate((prep_absent, prep_corrupt), start=1):
        out_dir = tmp_path / f"artifacts_{idx}"
        result = run_training_pipeline(
            prepared_dir=prep_dir,
            artifacts_dir=out_dir,
            poisson_grid=MINI_POISSON_GRID,
            rf_grid=MINI_RF_GRID,
            lgbm_grid=MINI_LGBM_GRID,
            seed=SEED,
        )
        assert result["model_selection"]["data_isolation"]["used_splits"] == ["train", "val_select"]
        assert result["model_selection"]["data_isolation"]["unused_splits"] == ["val_cal", "test"]
        assert result["model_selection"]["nfr02_status"] == "pending_test_evaluation"


def test_reproducibility_persistence_reload_and_manifest_hashes(tmp_path: Path) -> None:
    """Fixed seed reproduces identical predictions; saved models match reload and manifest SHA-256."""
    prep_dir = _create_prepared_fixture(tmp_path / "prep")
    art1 = tmp_path / "art1"
    art2 = tmp_path / "art2"

    res1 = run_training_pipeline(
        prepared_dir=prep_dir,
        artifacts_dir=art1,
        poisson_grid=MINI_POISSON_GRID,
        rf_grid=MINI_RF_GRID,
        lgbm_grid=MINI_LGBM_GRID,
        seed=SEED,
    )
    res2 = run_training_pipeline(
        prepared_dir=prep_dir,
        artifacts_dir=art2,
        poisson_grid=MINI_POISSON_GRID,
        rf_grid=MINI_RF_GRID,
        lgbm_grid=MINI_LGBM_GRID,
        seed=SEED,
    )

    val_df = pd.read_csv(prep_dir / "val_select.csv")
    X_val, _ = extract_features_and_target(val_df)

    manifest1 = json.loads((art1 / MODEL_MANIFEST_FILENAME).read_text(encoding="utf-8"))
    manifest2 = json.loads((art2 / MODEL_MANIFEST_FILENAME).read_text(encoding="utf-8"))

    assert manifest1["selected_model_id"] == manifest2["selected_model_id"]
    assert manifest1["best_overall_method"] == manifest2["best_overall_method"]

    # Check tuning CSV has exact row count for the mini grid (2 + 2 + 2 = 6).
    tuning_df = pd.read_csv(art1 / TUNING_RESULTS_FILENAME)
    assert len(tuning_df) == 6
    assert (tuning_df["status"] == "ok").all()
    assert (art1 / MODEL_SELECTION_FILENAME).is_file()

    for model_id in ("poisson", "random_forest", "lightgbm"):
        m1 = manifest1["models"][model_id]
        m2 = manifest2["models"][model_id]

        # Reproducible metrics across fixed-seed runs
        assert m1["val_select_metrics"]["mae"] == pytest.approx(
            m2["val_select_metrics"]["mae"], abs=1e-12
        )
        assert m1["val_select_metrics"]["rmse"] == pytest.approx(
            m2["val_select_metrics"]["rmse"], abs=1e-12
        )

        # Manifest SHA-256 and file size match actual disk artifact
        model_path1 = art1 / m1["artifact_path"]
        model_path2 = art2 / m2["artifact_path"]
        assert generate_data.sha256_file(model_path1) == m1["sha256"]
        assert model_path1.stat().st_size == m1["size_bytes"]
        assert m1["reload_verification"]["exact_match_within_1e_12"] is True

        # Reloaded models from run1 and run2 produce identical non-negative finite predictions
        p1 = postprocess_predictions(joblib.load(model_path1).predict(X_val))
        p2 = postprocess_predictions(joblib.load(model_path2).predict(X_val))
        assert np.allclose(p1, p2, rtol=0.0, atol=1e-12)
        assert (p1 >= 0.0).all()
        assert np.isfinite(p1).all()

    assert res1["model_selection"]["best_trained_model"] == res2["model_selection"]["best_trained_model"]


def test_selection_tie_breaking_and_baseline_win_handling(tmp_path: Path) -> None:
    """Verify deterministic tie-breaking and honest handling when baseline outperforms ML."""
    # 1. Explicit tie-breaking test: equal MAE -> lower RMSE wins; equal MAE & RMSE -> lower WAPE wins.
    candidates = [
        {
            "config_id": "c_high_rmse",
            "status": "ok",
            "train_time_sec": 0.1,
            "val_select_metrics": {"mae": 1.0, "rmse": 2.5, "wape": 20.0},
        },
        {
            "config_id": "c_low_rmse_high_wape",
            "status": "ok",
            "train_time_sec": 0.1,
            "val_select_metrics": {"mae": 1.0, "rmse": 2.0, "wape": 21.0},
        },
        {
            "config_id": "c_winner",
            "status": "ok",
            "train_time_sec": 0.5,
            "val_select_metrics": {"mae": 1.0, "rmse": 2.0, "wape": 19.5},
        },
    ]
    assert select_best_entry(candidates)["config_id"] == "c_winner"

    # 2. Honest handling when baseline outperforms all three ML models on VAL_SELECT.
    prep_base_wins = _create_prepared_fixture(
        tmp_path / "prep_base_wins",
        baseline_wins_mode=True,
    )
    art_dir = tmp_path / "art_base_wins"
    res = run_training_pipeline(
        prepared_dir=prep_base_wins,
        artifacts_dir=art_dir,
        poisson_grid=MINI_POISSON_GRID,
        rf_grid=MINI_RF_GRID,
        lgbm_grid=MINI_LGBM_GRID,
        seed=SEED,
    )
    selection = res["model_selection"]
    manifest = res["model_manifest"]

    assert selection["baseline_outperformed"] is True
    assert selection["best_overall_method"] == "baseline_persistence"
    assert selection["best_trained_model"] in ("poisson", "random_forest", "lightgbm")
    assert manifest["baseline_outperformed"] is True
    assert manifest["selected_model_id"] == selection["best_trained_model"]
    assert selection["best_trained_mae_improvement_vs_baseline_pct"] is None or (
        selection["best_trained_mae_improvement_vs_baseline_pct"] < 0.0
    )


def test_load_verified_model_blocks_tampered_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """load_verified_model must reject SHA-256 mismatch BEFORE calling joblib.load."""
    artifact_path = tmp_path / "dummy_model.joblib"
    joblib.dump({"weights": [1.0, 2.0]}, artifact_path)
    expected_sha = generate_data.sha256_file(artifact_path)

    loaded = load_verified_model(artifact_path, expected_sha)
    assert loaded == {"weights": [1.0, 2.0]}

    # Flip 1 byte on disk and prove joblib.load is never invoked on a tampered artifact.
    raw = bytearray(artifact_path.read_bytes())
    raw[-1] ^= 0x01
    artifact_path.write_bytes(bytes(raw))

    def forbid_joblib_load(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("joblib.load must not be called when SHA-256 fails")

    monkeypatch.setattr(joblib, "load", forbid_joblib_load)

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        load_verified_model(artifact_path, expected_sha)
