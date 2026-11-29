"""Final frozen-model calibration (VAL_CAL), evaluation (TEST), and plotting (LAB3-04).

Protocol invariants:
- Verifies SHA-256 of all prepared CSVs and all 3 frozen models before deserialization.
- NEVER modifies models/*.joblib, model_manifest.json, model_selection.json,
  tuning_results.csv, prepared/*.csv, or data_manifest.json.
- Calibrates nominal 80% intervals strictly on VAL_CAL and saves calibration.json
  before loading TEST.
- Evaluates all 4 methods on TEST (rolling one-day-ahead with realized past history),
  using a shared 1 000 x 14 day-block bootstrap matrix (seed=42).
- Defines image popularity segments and Top-10 hot images strictly from TRAIN.
- Generates 8 mandatory 300-DPI scientific figures in ml/artifacts/figures/.

Run:
    python -m ml.evaluate
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import time
from pathlib import Path
from typing import Any

import joblib
import lightgbm as lgb
import matplotlib
import numpy as np
import pandas as pd
import sklearn

import generate_data
from ml.calibration import (
    apply_prediction_intervals,
    calibrate_stratified_residuals,
    evaluate_intervals,
)
from ml.config import (
    BOOTSTRAP_CI_LEVEL,
    BOOTSTRAP_RESAMPLES,
    CALIBRATION_FILENAME,
    CATEGORICAL_FEATURE_COLUMNS,
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_PREPARED_DIR,
    EVALUATION_SUMMARY_FILENAME,
    FEATURE_COLUMNS,
    MANIFEST_FILENAME,
    MIN_STRATUM_SIZE,
    MODEL_COMPARISON_FILENAME,
    MODEL_MANIFEST_FILENAME,
    MODEL_SELECTION_FILENAME,
    NFR02_MIN_IMPROVEMENT_PCT,
    NFR07_MAX_BATCH_1000_SEC,
    NFR07_MAX_TRAIN_TIME_SEC,
    NOMINAL_COVERAGE,
    SEED,
    SPLIT_FILENAMES,
    TARGET_COLUMN,
    TEST_PREDICTIONS_FILENAME,
    TUNING_RESULTS_FILENAME,
)
from ml.metrics import (
    evaluate_predictions,
    postprocess_predictions,
    relative_improvement_pct,
)
from ml.plot_results import (
    MODEL_LABELS,
    MODEL_ORDER,
    plot_01_learning_curves,
    plot_02_predicted_vs_actual,
    plot_03_residuals_distribution,
    plot_04_feature_importance_shap,
    plot_05_model_comparison_ci,
    plot_06_hyperparameter_sensitivity,
    plot_07_error_analysis_by_popularity,
    plot_08_error_analysis_by_weekday_date,
)
from ml.persistence import load_verified_model
from ml.train import (
    build_lightgbm,
    build_poisson_pipeline,
    build_random_forest,
    extract_features_and_target,
    predict_baseline,
)

TRAINED_MODEL_IDS: tuple[str, ...] = ("poisson", "random_forest", "lightgbm")
LEARNING_CURVE_PREFIX_DAYS: tuple[int, ...] = (7, 14, 21, 28, 35, 42, 49)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _load_verified_split(
    prepared_dir: Path,
    data_manifest: dict[str, Any],
    split_name: str,
) -> tuple[pd.DataFrame, str]:
    """Verify SHA-256 of a prepared split CSV against data_manifest.json and load it."""
    filename = SPLIT_FILENAMES[split_name]
    csv_path = prepared_dir / filename
    if not csv_path.is_file():
        raise FileNotFoundError(f"Prepared split not found: {csv_path}")
    expected_sha = data_manifest["prepared_files"][filename]["sha256"]
    actual_sha = generate_data.sha256_file(csv_path)
    if actual_sha != expected_sha:
        raise ValueError(
            f"SHA-256 mismatch for {filename}: expected {expected_sha}, got {actual_sha}"
        )
    return pd.read_csv(csv_path), actual_sha


def predict_raw_and_postprocessed(
    model_id: str,
    model_obj: Any | None,
    X: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray]:
    """Produce finite raw predictions and clipped non-negative predictions."""
    if model_id == "baseline_persistence":
        raw = X["lag1"].to_numpy(dtype=np.float64)
        return raw, postprocess_predictions(raw)
    if model_obj is None:
        raise ValueError(f"Missing model object for '{model_id}'")
    raw = np.asarray(model_obj.predict(X), dtype=np.float64)
    if not np.isfinite(raw).all():
        raise ValueError(f"Model '{model_id}' produced NaN or Inf raw predictions")
    return raw, postprocess_predictions(raw)


def generate_shared_bootstrap_indices(
    n_dates: int,
    *,
    n_resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = SEED,
) -> np.ndarray:
    """Draw one shared (n_resamples x n_dates) calendar-date index matrix with replacement."""
    if n_dates < 1 or n_resamples < 1:
        raise ValueError("n_dates and n_resamples must be >= 1")
    rng = np.random.default_rng(seed)
    return rng.integers(0, n_dates, size=(n_resamples, n_dates), dtype=np.int64)


def compute_day_block_bootstrap_ci(
    dates: np.ndarray,
    y_true: np.ndarray,
    y_pred: np.ndarray,
    date_index_matrix: np.ndarray,
    *,
    ci_level: float = BOOTSTRAP_CI_LEVEL,
) -> dict[str, Any]:
    """Compute empirical day-block bootstrap CIs for global MAE, RMSE, and WAPE.

    Uses exact sufficient statistics per calendar date (sum of abs errors, sum of
    squared errors, count, sum of y_true), which is mathematically identical to
    recomputing global MAE, RMSE, and WAPE on the concatenated resampled rows.
    """
    unique_dates = np.array(sorted(set(str(d) for d in dates)))
    n_dates = int(unique_dates.size)
    if date_index_matrix.shape[1] != n_dates:
        raise ValueError(
            f"date_index_matrix width ({date_index_matrix.shape[1]}) != unique dates ({n_dates})"
        )

    yt = np.asarray(y_true, dtype=np.float64)
    yp = postprocess_predictions(y_pred)
    date_strs = np.asarray([str(d) for d in dates])

    day_n = np.empty(n_dates, dtype=np.float64)
    day_abs_err = np.empty(n_dates, dtype=np.float64)
    day_sq_err = np.empty(n_dates, dtype=np.float64)
    day_y_sum = np.empty(n_dates, dtype=np.float64)

    for idx, d_str in enumerate(unique_dates):
        mask = date_strs == d_str
        err = yt[mask] - yp[mask]
        day_n[idx] = float(np.sum(mask))
        day_abs_err[idx] = float(np.sum(np.abs(err)))
        day_sq_err[idx] = float(np.sum(err * err))
        day_y_sum[idx] = float(np.sum(yt[mask]))

    sampled_n = np.sum(day_n[date_index_matrix], axis=1)
    sampled_abs = np.sum(day_abs_err[date_index_matrix], axis=1)
    sampled_sq = np.sum(day_sq_err[date_index_matrix], axis=1)
    sampled_y = np.sum(day_y_sum[date_index_matrix], axis=1)

    mae_samples = sampled_abs / sampled_n
    rmse_samples = np.sqrt(sampled_sq / sampled_n)

    valid_wape_mask = sampled_y > 0.0
    valid_wape_count = int(np.sum(valid_wape_mask))
    wape_samples = (
        100.0 * sampled_abs[valid_wape_mask] / sampled_y[valid_wape_mask]
        if valid_wape_count > 0
        else np.array([], dtype=np.float64)
    )

    alpha = 1.0 - ci_level
    lo_pct = 100.0 * (alpha / 2.0)
    hi_pct = 100.0 * (1.0 - alpha / 2.0)

    def summarize(arr: np.ndarray) -> dict[str, Any]:
        if arr.size == 0:
            return {"ci_low": None, "ci_high": None, "std": None, "n_valid": 0}
        lo, hi = np.percentile(arr, [lo_pct, hi_pct])
        return {
            "ci_low": float(lo),
            "ci_high": float(hi),
            "std": float(np.std(arr, ddof=1)) if arr.size > 1 else 0.0,
            "n_valid": int(arr.size),
        }

    return {
        "n_resamples": int(date_index_matrix.shape[0]),
        "n_date_blocks": n_dates,
        "ci_level": float(ci_level),
        "mae": summarize(mae_samples),
        "rmse": summarize(rmse_samples),
        "wape": summarize(wape_samples),
        "valid_wape_resamples": valid_wape_count,
    }


def assign_train_popularity_segments(
    train_df: pd.DataFrame,
) -> tuple[dict[int, str], list[int], dict[str, Any]]:
    """Assign image popularity segments and Top-10 hot images strictly from TRAIN.

    Top-10 selection sorts deterministically by (-train_total_demand, image_id).
    """
    totals = train_df.groupby("image_id", sort=True)[TARGET_COLUMN].sum()
    ranked = sorted(
        ((int(img_id), float(total)) for img_id, total in totals.items()),
        key=lambda item: (-item[1], item[0]),
    )
    top_10_ids = [img_id for img_id, _ in ranked[:10]]
    top_10_set = set(top_10_ids)

    img_to_segment: dict[int, str] = {}
    counts_by_seg = {"very_low_tail": 0, "low": 0, "medium_high": 0, "top_10_hot": 0}
    for img_id, total in ranked:
        if img_id in top_10_set:
            seg = "top_10_hot"
        elif total >= 49.0:
            seg = "medium_high"
        elif total >= 10.0:
            seg = "low"
        else:
            seg = "very_low_tail"
        img_to_segment[img_id] = seg
        counts_by_seg[seg] += 1

    meta = {
        "source_split": "train",
        "top_10_tie_breaking": "(-train_total_demand, image_id)",
        "top_10_image_ids": top_10_ids,
        "top_10_train_totals": {str(img_id): float(totals.loc[img_id]) for img_id in top_10_ids},
        "segment_definitions": {
            "top_10_hot": "Top-10 images by total TRAIN demand",
            "medium_high": "Non-top-10 images with TRAIN total >= 49 (>= 1.0 req/day)",
            "low": "Non-top-10 images with 10 <= TRAIN total < 49",
            "very_low_tail": "Non-top-10 images with TRAIN total < 10",
        },
        "image_counts_by_segment": counts_by_seg,
    }
    return img_to_segment, top_10_ids, meta


def analyze_errors_on_test(
    test_df: pd.DataFrame,
    predictions_by_model: dict[str, np.ndarray],
    img_to_segment: dict[int, str],
) -> dict[str, Any]:
    """Compute segment, target-regime, weekday, calendar-date, and bias error breakdown."""
    y_true = test_df[TARGET_COLUMN].to_numpy(dtype=np.float64)
    image_ids = test_df["image_id"].to_numpy(dtype=np.int64)
    dates = test_df["date"].astype(str).to_numpy()
    weekdays = test_df["weekday"].to_numpy(dtype=np.int64)
    segments = np.array([img_to_segment[int(i)] for i in image_ids], dtype=object)

    def _subset_stats(mask: np.ndarray, yp: np.ndarray) -> dict[str, Any]:
        n = int(np.sum(mask))
        if n == 0:
            return {
                "n_rows": 0,
                "actual_sum": 0.0,
                "mae": None,
                "rmse": None,
                "wape": None,
                "bias_pred_minus_actual": None,
            }
        yt_sub = y_true[mask]
        yp_sub = yp[mask]
        metrics = evaluate_predictions(yt_sub, yp_sub, apply_postprocess=False)
        return {
            "n_rows": n,
            "actual_sum": float(np.sum(yt_sub)),
            "mae": metrics["mae"],
            "rmse": metrics["rmse"],
            "wape": metrics["wape"],
            "bias_pred_minus_actual": float(np.mean(yp_sub - yt_sub)),
        }

    by_model: dict[str, Any] = {}
    unique_dates = sorted(set(dates.tolist()))
    for model_id in MODEL_ORDER:
        yp = predictions_by_model[model_id]
        diff = y_true - yp  # positive = underestimation, negative = overestimation

        by_pop = {
            seg: _subset_stats(segments == seg, yp)
            for seg in ("very_low_tail", "low", "medium_high", "top_10_hot")
        }
        by_target_regime = {
            "zero_actual": _subset_stats(y_true == 0.0, yp),
            "low_actual_1_to_4": _subset_stats((y_true >= 1.0) & (y_true <= 4.0), yp),
            "medium_actual_5_to_19": _subset_stats((y_true >= 5.0) & (y_true <= 19.0), yp),
            "high_peak_20_plus": _subset_stats(y_true >= 20.0, yp),
        }
        by_weekday = {str(wd): _subset_stats(weekdays == wd, yp) for wd in range(7)}
        by_date = {d_str: _subset_stats(dates == d_str, yp) for d_str in unique_dates}

        by_model[model_id] = {
            "overall_bias_pred_minus_actual": float(np.mean(yp - y_true)),
            "mean_underestimation_when_under": (
                float(np.mean(diff[diff > 0.0])) if np.any(diff > 0.0) else 0.0
            ),
            "mean_overestimation_when_over": (
                float(np.mean(-diff[diff < 0.0])) if np.any(diff < 0.0) else 0.0
            ),
            "large_underestimation_ge_5_count": int(np.sum(diff >= 5.0)),
            "large_overestimation_ge_5_count": int(np.sum(diff <= -5.0)),
            "max_underestimation": float(np.max(diff)),
            "max_overestimation": float(np.max(-diff)),
            "by_popularity_segment": by_pop,
            "by_target_regime": by_target_regime,
            "by_weekday": by_weekday,
            "by_date": by_date,
        }

    return {"by_model": by_model}


def compute_lgbm_shap_analysis(
    lgbm_model: Any,
    X_test: pd.DataFrame,
    raw_predictions: np.ndarray,
    postprocessed_predictions: np.ndarray,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Compute exact TreeSHAP contributions via LightGBM pred_contrib=True on X_test.

    Verifies exact additivity against raw_predictions BEFORE clipping.
    """
    if list(X_test.columns) != list(FEATURE_COLUMNS):
        raise ValueError(f"Unexpected feature order for SHAP: {list(X_test.columns)}")

    contrib = np.asarray(lgbm_model.predict(X_test, pred_contrib=True), dtype=np.float64)
    if contrib.shape != (len(X_test), len(FEATURE_COLUMNS) + 1):
        raise ValueError(f"Unexpected pred_contrib shape: {contrib.shape}")

    shap_values = contrib[:, : len(FEATURE_COLUMNS)]
    base_values = contrib[:, len(FEATURE_COLUMNS)]
    reconstructed = base_values + np.sum(shap_values, axis=1)
    additivity_err = np.abs(reconstructed - raw_predictions)
    max_add_err = float(np.max(additivity_err))
    mean_add_err = float(np.mean(additivity_err))
    if max_add_err >= 1e-5:
        raise RuntimeError(
            f"SHAP additivity check failed: max_abs_error={max_add_err} >= 1e-5"
        )

    clipped_mask = raw_predictions < 0.0
    n_clipped = int(np.sum(clipped_mask))

    global_mean_abs = {
        col: float(np.mean(np.abs(shap_values[:, idx])))
        for idx, col in enumerate(FEATURE_COLUMNS)
    }
    global_mean_signed = {
        col: float(np.mean(shap_values[:, idx]))
        for idx, col in enumerate(FEATURE_COLUMNS)
    }
    ranking = sorted(global_mean_abs.keys(), key=lambda c: -global_mean_abs[c])

    summary = {
        "method": "LightGBM native TreeSHAP (predict(..., pred_contrib=True))",
        "model_id": "lightgbm",
        "explanation_scale": "raw_demand_units_before_clipping",
        "source_split": "test",
        "n_observations": int(len(X_test)),
        "base_value": float(base_values[0]),
        "additivity_check": {
            "passed_within_1e_5": True,
            "max_abs_error_vs_raw_prediction": max_add_err,
            "mean_abs_error_vs_raw_prediction": mean_add_err,
        },
        "clipping_impact": {
            "n_negative_raw_predictions": n_clipped,
            "pct_negative_raw_predictions": float(100.0 * n_clipped / len(X_test)),
            "min_raw_prediction": float(np.min(raw_predictions)),
            "max_abs_clipping_delta": float(
                np.max(np.abs(postprocessed_predictions - raw_predictions))
            ),
        },
        "global_mean_abs_shap": global_mean_abs,
        "global_mean_signed_shap": global_mean_signed,
        "feature_ranking": ranking,
    }
    return shap_values, summary


def benchmark_inference(
    models: dict[str, Any],
    X_test: pd.DataFrame,
    load_times_ms: dict[str, float],
    *,
    single_warmup: int = 20,
    single_repeats: int = 200,
    batch_warmup: int = 5,
    batch_repeats: int = 30,
) -> dict[str, Any]:
    """Benchmark single-item and 1 000-row batch inference separately from disk load."""
    batch_1000 = X_test.iloc[:1000].copy()
    single_rows = [X_test.iloc[[i % len(X_test)]].copy() for i in range(single_repeats)]

    results: dict[str, Any] = {}
    for model_id in MODEL_ORDER:
        model_obj = models.get(model_id)

        # Warmup single-row calls
        for i in range(single_warmup):
            predict_raw_and_postprocessed(model_id, model_obj, single_rows[i % len(single_rows)])

        single_times_ms: list[float] = []
        for row_df in single_rows:
            t0 = time.perf_counter()
            predict_raw_and_postprocessed(model_id, model_obj, row_df)
            single_times_ms.append((time.perf_counter() - t0) * 1000.0)

        # Warmup batch-1000 calls
        for _ in range(batch_warmup):
            predict_raw_and_postprocessed(model_id, model_obj, batch_1000)

        batch_times_sec: list[float] = []
        for _ in range(batch_repeats):
            t0 = time.perf_counter()
            predict_raw_and_postprocessed(model_id, model_obj, batch_1000)
            batch_times_sec.append(time.perf_counter() - t0)

        s_arr = np.asarray(single_times_ms, dtype=np.float64)
        b_arr = np.asarray(batch_times_sec, dtype=np.float64)
        results[model_id] = {
            "disk_load_and_sha256_ms": float(load_times_ms.get(model_id, 0.0)),
            "single_inference_ms": {
                "mean": float(np.mean(s_arr)),
                "median": float(np.median(s_arr)),
                "p95": float(np.percentile(s_arr, 95)),
                "repeats": int(single_repeats),
            },
            "batch_1000_inference_sec": {
                "mean": float(np.mean(b_arr)),
                "median": float(np.median(b_arr)),
                "p95": float(np.percentile(b_arr, 95)),
                "repeats": int(batch_repeats),
            },
            "nfr07_batch_1000_under_5s": bool(float(np.mean(b_arr)) <= NFR07_MAX_BATCH_1000_SEC),
        }

    return {
        "methodology": (
            "Separate single-row (1-row DataFrame predict, 20 warmup + 200 timed calls) and "
            "batch-1000 (1000-row DataFrame predict, 5 warmup + 30 timed calls) timings; "
            "disk load + SHA-256 verification measured separately."
        ),
        "by_model": results,
    }


def compute_auxiliary_learning_curves(
    train_df: pd.DataFrame,
    val_select_df: pd.DataFrame,
    model_manifest: dict[str, Any],
) -> dict[str, Any]:
    """Auxiliary prefix learning curves strictly on TRAIN -> VAL_SELECT (no TEST, no saved-model edits)."""
    unique_train_dates = sorted(train_df["date"].astype(str).unique().tolist())
    X_val, y_val = extract_features_and_target(val_select_df)
    baseline_val_mae = float(
        evaluate_predictions(y_val, predict_baseline(X_val), apply_postprocess=False)["mae"]
    )

    p_hp = model_manifest["models"]["poisson"]["hyperparameters"]
    rf_hp = model_manifest["models"]["random_forest"]["hyperparameters"]
    lgbm_hp = model_manifest["models"]["lightgbm"]["hyperparameters"]

    prefix_days = [d for d in LEARNING_CURVE_PREFIX_DAYS if d <= len(unique_train_dates)]
    prefix_mae: dict[str, list[float]] = {m: [] for m in TRAINED_MODEL_IDS}

    for n_days in prefix_days:
        allowed_dates = set(unique_train_dates[:n_days])
        sub_df = train_df[train_df["date"].astype(str).isin(allowed_dates)]
        X_sub, y_sub = extract_features_and_target(sub_df)

        # Poisson auxiliary fit
        p_model = build_poisson_pipeline(
            alpha=p_hp["alpha"],
            numeric_transform=p_hp["numeric_transform"],
            max_iter=p_hp["max_iter"],
        )
        p_model.fit(X_sub, y_sub)
        prefix_mae["poisson"].append(
            float(evaluate_predictions(y_val, p_model.predict(X_val))["mae"])
        )

        # RandomForest auxiliary fit
        rf_model = build_random_forest(
            n_estimators=rf_hp["n_estimators"],
            max_depth=rf_hp["max_depth"],
            min_samples_leaf=rf_hp["min_samples_leaf"],
            max_features=rf_hp["max_features"],
            seed=SEED,
        )
        rf_model.fit(X_sub, y_sub)
        prefix_mae["random_forest"].append(
            float(evaluate_predictions(y_val, rf_model.predict(X_val))["mae"])
        )

        # LightGBM auxiliary fit with exact fixed best_iteration from LAB3-03
        lgbm_aux = build_lightgbm(
            objective=lgbm_hp["objective"],
            num_leaves=lgbm_hp["num_leaves"],
            min_child_samples=lgbm_hp["min_child_samples"],
            learning_rate=lgbm_hp["learning_rate"],
            n_estimators=int(model_manifest["models"]["lightgbm"]["actual_iterations"]),
            seed=SEED,
        )
        lgbm_aux.fit(
            X_sub,
            y_sub,
            categorical_feature=list(CATEGORICAL_FEATURE_COLUMNS),
        )
        prefix_mae["lightgbm"].append(
            float(evaluate_predictions(y_val, lgbm_aux.predict(X_val))["mae"])
        )

    # Full-TRAIN LightGBM iteration curve on TRAIN vs VAL_SELECT for Plot 1 right panel
    X_train_full, y_train_full = extract_features_and_target(train_df)
    lgbm_iter_model = build_lightgbm(
        objective=lgbm_hp["objective"],
        num_leaves=lgbm_hp["num_leaves"],
        min_child_samples=lgbm_hp["min_child_samples"],
        learning_rate=lgbm_hp["learning_rate"],
        n_estimators=lgbm_hp["n_estimators"],
        seed=SEED,
    )
    evals_result: dict[str, Any] = {}
    lgbm_iter_model.fit(
        X_train_full,
        y_train_full,
        eval_X=(X_train_full, X_val),
        eval_y=(y_train_full, y_val),
        eval_names=["train", "val_select"],
        categorical_feature=list(CATEGORICAL_FEATURE_COLUMNS),
        callbacks=[
            lgb.early_stopping(
                stopping_rounds=lgbm_hp["early_stopping_rounds"],
                first_metric_only=True,
                verbose=False,
            ),
            lgb.record_evaluation(evals_result),
        ],
    )
    train_l1 = [float(v) for v in evals_result["train"]["l1"]]
    val_l1 = [float(v) for v in evals_result["val_select"]["l1"]]

    return {
        "source_splits": ["train", "val_select"],
        "uses_test": False,
        "modifies_saved_models": False,
        "baseline_val_select_mae": baseline_val_mae,
        "prefix_days": prefix_days,
        "prefix_val_select_mae": prefix_mae,
        "lgbm_iteration_curve": {
            "iterations": list(range(1, len(val_l1) + 1)),
            "train_l1": train_l1,
            "val_select_l1": val_l1,
            "best_iteration": int(lgbm_iter_model.best_iteration_),
        },
    }


def _write_test_predictions_csv(
    path: Path,
    test_df: pd.DataFrame,
    raw_by_model: dict[str, np.ndarray],
    pred_by_model: dict[str, np.ndarray],
    bounds_by_model: dict[str, tuple[np.ndarray, np.ndarray]],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image_ids = test_df["image_id"].to_numpy(dtype=np.int64)
    dates = test_df["date"].astype(str).to_numpy()
    targets = test_df[TARGET_COLUMN].to_numpy(dtype=np.int64)

    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(
            (
                "model_id",
                "image_id",
                "date",
                "target_count",
                "raw_prediction",
                "prediction",
                "lower",
                "upper",
            )
        )
        for model_id in MODEL_ORDER:
            raw = raw_by_model[model_id]
            pred = pred_by_model[model_id]
            lo, hi = bounds_by_model[model_id]
            for i in range(len(test_df)):
                writer.writerow(
                    (
                        model_id,
                        int(image_ids[i]),
                        dates[i],
                        int(targets[i]),
                        f"{raw[i]:.9f}",
                        f"{pred[i]:.9f}",
                        f"{lo[i]:.9f}",
                        f"{hi[i]:.9f}",
                    )
                )


def _write_model_comparison_csv(
    path: Path,
    eval_models: dict[str, Any],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = (
        "model_id",
        "algorithm",
        "config_id",
        "val_select_mae",
        "val_select_rmse",
        "val_select_wape",
        "val_cal_mae",
        "val_cal_rmse",
        "val_cal_wape",
        "test_mae",
        "test_mae_ci95_low",
        "test_mae_ci95_high",
        "test_rmse",
        "test_rmse_ci95_low",
        "test_rmse_ci95_high",
        "test_wape",
        "test_wape_ci95_low",
        "test_wape_ci95_high",
        "test_mae_improvement_vs_baseline_pct",
        "test_picp_pct",
        "test_mpiw",
        "train_time_sec_incl_val_pred",
        "single_inference_mean_ms",
        "batch_1000_inference_mean_sec",
        "artifact_size_bytes",
        "model_sha256",
    )
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(columns)
        for model_id in MODEL_ORDER:
            m = eval_models[model_id]
            vs = m["val_select_metrics"]
            vc = m["val_cal_metrics"]
            tm = m["test_metrics"]
            ci = m["test_bootstrap_ci_95"]
            iv = m["test_interval_metrics"]
            bm = m["inference_benchmark"]
            writer.writerow(
                (
                    model_id,
                    m["algorithm"],
                    m["config_id"],
                    f"{vs['mae']:.9f}",
                    f"{vs['rmse']:.9f}",
                    "" if vs["wape"] is None else f"{vs['wape']:.9f}",
                    f"{vc['mae']:.9f}",
                    f"{vc['rmse']:.9f}",
                    "" if vc["wape"] is None else f"{vc['wape']:.9f}",
                    f"{tm['mae']:.9f}",
                    f"{ci['mae']['ci_low']:.9f}",
                    f"{ci['mae']['ci_high']:.9f}",
                    f"{tm['rmse']:.9f}",
                    f"{ci['rmse']['ci_low']:.9f}",
                    f"{ci['rmse']['ci_high']:.9f}",
                    "" if tm["wape"] is None else f"{tm['wape']:.9f}",
                    "" if ci["wape"]["ci_low"] is None else f"{ci['wape']['ci_low']:.9f}",
                    "" if ci["wape"]["ci_high"] is None else f"{ci['wape']['ci_high']:.9f}",
                    ""
                    if m["test_mae_improvement_vs_baseline_pct"] is None
                    else f"{m['test_mae_improvement_vs_baseline_pct']:.6f}",
                    f"{iv['picp_pct']:.6f}",
                    f"{iv['mpiw']:.9f}",
                    f"{m['train_time_sec']:.6f}",
                    f"{bm['single_inference_ms']['mean']:.6f}",
                    f"{bm['batch_1000_inference_sec']['mean']:.6f}",
                    "" if m["size_bytes"] is None else m["size_bytes"],
                    "" if m["sha256"] is None else m["sha256"],
                )
            )


def run_evaluation_pipeline(
    *,
    prepared_dir: Path = DEFAULT_PREPARED_DIR,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    generate_plots: bool = True,
    seed: int = SEED,
) -> dict[str, Any]:
    """Execute frozen-model VAL_CAL calibration, one-shot TEST evaluation, and plotting."""
    prepared_dir = Path(prepared_dir)
    artifacts_dir = Path(artifacts_dir)
    figures_dir = artifacts_dir / "figures"

    data_manifest_path = prepared_dir / MANIFEST_FILENAME
    model_manifest_path = artifacts_dir / MODEL_MANIFEST_FILENAME
    model_selection_path = artifacts_dir / MODEL_SELECTION_FILENAME
    tuning_csv_path = artifacts_dir / TUNING_RESULTS_FILENAME

    data_manifest = json.loads(data_manifest_path.read_text(encoding="utf-8"))
    model_manifest = json.loads(model_manifest_path.read_text(encoding="utf-8"))
    model_selection = json.loads(model_selection_path.read_text(encoding="utf-8"))
    tuning_df = pd.read_csv(tuning_csv_path)

    # 1. Verify cross-manifest integrity (including data_manifest.json SHA-256) and load TRAIN + VAL_SELECT.
    actual_data_manifest_sha = generate_data.sha256_file(data_manifest_path)
    expected_data_manifest_sha = model_manifest["training_data"].get("data_manifest_sha256")
    if expected_data_manifest_sha != actual_data_manifest_sha:
        raise ValueError(
            f"data_manifest.json SHA-256 mismatch vs model_manifest.json: "
            f"expected {expected_data_manifest_sha}, got {actual_data_manifest_sha}"
        )
    train_df, train_sha = _load_verified_split(prepared_dir, data_manifest, "train")
    val_select_df, val_select_sha = _load_verified_split(prepared_dir, data_manifest, "val_select")
    if model_manifest["training_data"]["train"]["sha256"] != train_sha:
        raise ValueError("train.csv SHA-256 does not match model_manifest.json")
    if model_manifest["training_data"]["val_select"]["sha256"] != val_select_sha:
        raise ValueError("val_select.csv SHA-256 does not match model_manifest.json")

    # 2. Load frozen models with mandatory pre-deserialization SHA-256 verification.
    loaded_models: dict[str, Any] = {"baseline_persistence": None}
    load_times_ms: dict[str, float] = {"baseline_persistence": 0.0}
    for model_id in TRAINED_MODEL_IDS:
        entry = model_manifest["models"][model_id]
        model_path = artifacts_dir / entry["artifact_path"]
        t0 = time.perf_counter()
        loaded_models[model_id] = load_verified_model(model_path, entry["sha256"])
        load_times_ms[model_id] = (time.perf_counter() - t0) * 1000.0

    # 3. PHASE A: Calibrate nominal 80% intervals strictly on VAL_CAL BEFORE loading TEST.
    val_cal_df, val_cal_sha = _load_verified_split(prepared_dir, data_manifest, "val_cal")
    X_val_cal, y_val_cal = extract_features_and_target(val_cal_df)

    calibration_by_model: dict[str, Any] = {}
    val_cal_metrics_by_model: dict[str, Any] = {}
    for model_id in MODEL_ORDER:
        _, pred_vc = predict_raw_and_postprocessed(model_id, loaded_models[model_id], X_val_cal)
        val_cal_metrics_by_model[model_id] = evaluate_predictions(
            y_val_cal, pred_vc, apply_postprocess=False
        )
        cal = calibrate_stratified_residuals(
            y_val_cal,
            pred_vc,
            nominal_coverage=NOMINAL_COVERAGE,
            min_stratum_size=MIN_STRATUM_SIZE,
        )
        cal["model_id"] = model_id
        cal["model_sha256"] = (
            None if model_id == "baseline_persistence" else model_manifest["models"][model_id]["sha256"]
        )
        cal["val_cal_sha256"] = val_cal_sha
        cal["val_cal_metrics"] = val_cal_metrics_by_model[model_id]
        calibration_by_model[model_id] = cal

    calibration_payload = {
        "schema_version": "1.0",
        "calibration_split": "val_cal",
        "val_cal_sha256": val_cal_sha,
        "val_cal_n_rows": int(len(val_cal_df)),
        "val_cal_date_range": [
            str(val_cal_df["date"].min()),
            str(val_cal_df["date"].max()),
        ],
        "nominal_coverage": NOMINAL_COVERAGE,
        "min_stratum_size": MIN_STRATUM_SIZE,
        "models": calibration_by_model,
    }
    _write_json(artifacts_dir / CALIBRATION_FILENAME, calibration_payload)

    # 4. Define popularity segments and Top-10 strictly from TRAIN before opening TEST.
    img_to_segment, top_10_ids, popularity_meta = assign_train_popularity_segments(train_df)

    # 5. PHASE B: One-shot final evaluation on TEST using frozen models & frozen calibration.
    test_df, test_sha = _load_verified_split(prepared_dir, data_manifest, "test")
    X_test, y_test = extract_features_and_target(test_df)
    test_dates = test_df["date"].astype(str).to_numpy()
    n_test_dates = len(set(test_dates.tolist()))
    shared_boot_indices = generate_shared_bootstrap_indices(
        n_test_dates, n_resamples=BOOTSTRAP_RESAMPLES, seed=seed
    )

    raw_by_model: dict[str, np.ndarray] = {}
    pred_by_model: dict[str, np.ndarray] = {}
    bounds_by_model: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    test_metrics_by_model: dict[str, dict[str, float | None]] = {}
    bootstrap_by_model: dict[str, dict[str, Any]] = {}
    interval_metrics_by_model: dict[str, dict[str, Any]] = {}

    for model_id in MODEL_ORDER:
        raw_p, post_p = predict_raw_and_postprocessed(model_id, loaded_models[model_id], X_test)
        lo, hi = apply_prediction_intervals(post_p, calibration_by_model[model_id])
        raw_by_model[model_id] = raw_p
        pred_by_model[model_id] = post_p
        bounds_by_model[model_id] = (lo, hi)

        test_metrics_by_model[model_id] = evaluate_predictions(
            y_test, post_p, apply_postprocess=False
        )
        bootstrap_by_model[model_id] = compute_day_block_bootstrap_ci(
            test_dates,
            y_test,
            post_p,
            shared_boot_indices,
            ci_level=BOOTSTRAP_CI_LEVEL,
        )
        interval_metrics_by_model[model_id] = evaluate_intervals(y_test, post_p, lo, hi)

    _write_test_predictions_csv(
        artifacts_dir / TEST_PREDICTIONS_FILENAME,
        test_df,
        raw_by_model,
        pred_by_model,
        bounds_by_model,
    )

    # 6. NFR-02 verification on VAL_SELECT-selected model & objective TEST rankings.
    selected_model_id = str(model_manifest["selected_model_id"])
    baseline_test_mae = float(test_metrics_by_model["baseline_persistence"]["mae"])
    selected_test_mae = float(test_metrics_by_model[selected_model_id]["mae"])
    selected_improvement_pct = relative_improvement_pct(baseline_test_mae, selected_test_mae)

    if selected_improvement_pct is None:
        nfr02_status = "UNDEFINED"
    elif selected_improvement_pct >= NFR02_MIN_IMPROVEMENT_PCT:
        nfr02_status = "PASS"
    else:
        nfr02_status = "FAIL"

    best_overall_on_test = min(
        MODEL_ORDER,
        key=lambda m: (
            float(test_metrics_by_model[m]["mae"]),
            float(test_metrics_by_model[m]["rmse"]),
            m,
        ),
    )
    best_trained_on_test = min(
        TRAINED_MODEL_IDS,
        key=lambda m: (
            float(test_metrics_by_model[m]["mae"]),
            float(test_metrics_by_model[m]["rmse"]),
            m,
        ),
    )

    # 7. Inference benchmarks, error analysis, SHAP (for lgbm_11), and auxiliary learning curves.
    benchmark_summary = benchmark_inference(loaded_models, X_test, load_times_ms)
    error_analysis = analyze_errors_on_test(test_df, pred_by_model, img_to_segment)
    shap_matrix, shap_summary = compute_lgbm_shap_analysis(
        loaded_models["lightgbm"],
        X_test,
        raw_by_model["lightgbm"],
        pred_by_model["lightgbm"],
    )
    learning_curves = compute_auxiliary_learning_curves(train_df, val_select_df, model_manifest)

    # 8. Assemble per-model evaluation summary and model_comparison.csv.
    eval_models: dict[str, Any] = {}
    for model_id in MODEL_ORDER:
        if model_id == "baseline_persistence":
            alg = "Persistence (lag1)"
            cfg_id = "baseline_persistence"
            vs_metrics = model_selection["models"]["baseline_persistence"]["val_select_metrics"]
            train_time = 0.0
            size_bytes = None
            sha256 = None
        else:
            m_entry = model_manifest["models"][model_id]
            alg = m_entry["algorithm"]
            cfg_id = m_entry["config_id"]
            vs_metrics = m_entry["val_select_metrics"]
            train_time = float(m_entry["train_time_sec"])
            size_bytes = int(m_entry["size_bytes"])
            sha256 = m_entry["sha256"]

        eval_models[model_id] = {
            "model_id": model_id,
            "algorithm": alg,
            "config_id": cfg_id,
            "sha256": sha256,
            "size_bytes": size_bytes,
            "train_time_sec": train_time,
            "train_time_note": (
                "No training required"
                if model_id == "baseline_persistence"
                else "Historical LAB3-03 train_time_sec includes fit + VAL_SELECT predict"
            ),
            "val_select_metrics": vs_metrics,
            "val_cal_metrics": val_cal_metrics_by_model[model_id],
            "test_metrics": test_metrics_by_model[model_id],
            "test_mae_improvement_vs_baseline_pct": relative_improvement_pct(
                baseline_test_mae, float(test_metrics_by_model[model_id]["mae"])
            ),
            "test_bootstrap_ci_95": bootstrap_by_model[model_id],
            "test_interval_metrics": interval_metrics_by_model[model_id],
            "inference_benchmark": benchmark_summary["by_model"][model_id],
        }

    _write_model_comparison_csv(artifacts_dir / MODEL_COMPARISON_FILENAME, eval_models)

    # 9. Generate all 8 mandatory scientific figures (300 DPI PNG).
    figure_paths: list[str] = []
    if generate_plots:
        selected_label = f"{MODEL_LABELS[selected_model_id]} ({eval_models[selected_model_id]['config_id']})"
        plot_01_learning_curves(learning_curves, figures_dir / "01_learning_curves.png")
        plot_02_predicted_vs_actual(
            y_test,
            pred_by_model[selected_model_id],
            selected_label,
            float(test_metrics_by_model[selected_model_id]["mae"]),
            float(test_metrics_by_model[selected_model_id]["rmse"]),
            figures_dir / "02_predicted_vs_actual.png",
        )
        plot_03_residuals_distribution(
            y_test,
            pred_by_model[selected_model_id],
            selected_label,
            figures_dir / "03_residuals_distribution.png",
        )
        plot_04_feature_importance_shap(
            shap_matrix,
            X_test,
            shap_summary,
            selected_label,
            figures_dir / "04_feature_importance_shap.png",
        )
        plot_05_model_comparison_ci(eval_models, figures_dir / "05_model_comparison_ci.png")
        plot_06_hyperparameter_sensitivity(
            tuning_df, figures_dir / "06_hyperparameter_sensitivity.png"
        )
        plot_07_error_analysis_by_popularity(
            error_analysis, figures_dir / "07_error_analysis_by_popularity.png"
        )
        plot_08_error_analysis_by_weekday_date(
            error_analysis, figures_dir / "08_error_analysis_by_weekday_date.png"
        )
        figure_paths = [
            f"figures/{name}"
            for name in (
                "01_learning_curves.png",
                "02_predicted_vs_actual.png",
                "03_residuals_distribution.png",
                "04_feature_importance_shap.png",
                "05_model_comparison_ci.png",
                "06_hyperparameter_sensitivity.png",
                "07_error_analysis_by_popularity.png",
                "08_error_analysis_by_weekday_date.png",
            )
        ]

    # 10. Save evaluation_summary.json (never mutating model_manifest.json).
    evaluation_summary = {
        "schema_version": "1.0",
        "seed": seed,
        "feature_columns": list(FEATURE_COLUMNS),
        "target_column": TARGET_COLUMN,
        "protocol": {
            "forecasting_regime": "rolling_one_day_ahead_with_realized_past_history",
            "synthetic_data_separated_from_live_runtime": True,
            "calibration_split": "val_cal",
            "evaluation_split": "test",
            "bootstrap_method": "shared_calendar_date_block_bootstrap",
            "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
            "bootstrap_ci_level": BOOTSTRAP_CI_LEVEL,
            "bootstrap_limitations": (
                "Only 14 calendar date blocks in TEST; resampling independent calendar days "
                "breaks multi-day/weekly serial dependence. 95% CIs represent empirical "
                "day-level dispersion rather than a strict asymptotic coverage guarantee."
            ),
            "interval_limitations": (
                "Nominal 80% split-residual intervals calibrated on VAL_CAL without i.i.d. "
                "exchangeability guarantee on autocorrelated time series; empirical PICP and "
                "MPIW are reported honestly on TEST."
            ),
        },
        "provenance": {
            "data_manifest_sha256": generate_data.sha256_file(data_manifest_path),
            "model_manifest_sha256": generate_data.sha256_file(model_manifest_path),
            "model_selection_sha256": generate_data.sha256_file(model_selection_path),
            "tuning_results_sha256": generate_data.sha256_file(tuning_csv_path),
            "splits_sha256": {
                "train.csv": train_sha,
                "val_select.csv": val_select_sha,
                "val_cal.csv": val_cal_sha,
                "test.csv": test_sha,
            },
            "models_sha256": {
                m: model_manifest["models"][m]["sha256"] for m in TRAINED_MODEL_IDS
            },
        },
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
            "numpy": np.__version__,
            "pandas": pd.__version__,
            "scikit_learn": sklearn.__version__,
            "lightgbm": lgb.__version__,
            "joblib": joblib.__version__,
            "matplotlib": matplotlib.__version__,
        },
        "selection_and_nfr02": {
            "selected_model_on_val_select": selected_model_id,
            "best_overall_method_on_test": best_overall_on_test,
            "best_trained_model_on_test": best_trained_on_test,
            "selected_model_test_mae_improvement_vs_baseline_pct": selected_improvement_pct,
            "nfr02_threshold_pct": NFR02_MIN_IMPROVEMENT_PCT,
            "nfr02_status": nfr02_status,
        },
        "nfr07_check": {
            "train_time_threshold_sec": NFR07_MAX_TRAIN_TIME_SEC,
            "selected_model_train_time_sec": float(eval_models[selected_model_id]["train_time_sec"]),
            "train_time_note": (
                "Historical LAB3-03 train_time_sec includes fit on TRAIN + predict on VAL_SELECT."
            ),
            "selected_model_train_under_600s": bool(
                float(eval_models[selected_model_id]["train_time_sec"]) <= NFR07_MAX_TRAIN_TIME_SEC
            ),
            "batch_1000_threshold_sec": NFR07_MAX_BATCH_1000_SEC,
            "selected_model_batch_1000_mean_sec": benchmark_summary["by_model"][selected_model_id][
                "batch_1000_inference_sec"
            ]["mean"],
            "selected_model_batch_under_5s": bool(
                benchmark_summary["by_model"][selected_model_id]["nfr07_batch_1000_under_5s"]
            ),
            "selected_model_status": (
                "PASS"
                if (
                    float(eval_models[selected_model_id]["train_time_sec"]) <= NFR07_MAX_TRAIN_TIME_SEC
                    and benchmark_summary["by_model"][selected_model_id]["nfr07_batch_1000_under_5s"]
                )
                else "FAIL"
            ),
            "all_models_under_thresholds": all(
                (
                    float(eval_models[m]["train_time_sec"]) <= NFR07_MAX_TRAIN_TIME_SEC
                    and benchmark_summary["by_model"][m]["nfr07_batch_1000_under_5s"]
                )
                for m in MODEL_ORDER
            ),
        },
        "models": eval_models,
        "popularity_segments_meta": popularity_meta,
        "error_analysis": error_analysis,
        "shap_analysis": shap_summary,
        "learning_curves": learning_curves,
        "inference_benchmark_methodology": benchmark_summary["methodology"],
        "figures": figure_paths,
    }
    _write_json(artifacts_dir / EVALUATION_SUMMARY_FILENAME, evaluation_summary)
    return evaluation_summary


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for ``python -m ml.evaluate``."""
    parser = argparse.ArgumentParser(
        description="Calibrate intervals on VAL_CAL, evaluate frozen models on TEST, and generate 8 plots."
    )
    parser.add_argument("--prepared-dir", type=Path, default=DEFAULT_PREPARED_DIR)
    parser.add_argument("--artifacts-dir", type=Path, default=DEFAULT_ARTIFACTS_DIR)
    parser.add_argument("--no-plots", action="store_true", help="Skip generating PNG figures.")
    args = parser.parse_args(argv)
    summary = run_evaluation_pipeline(
        prepared_dir=args.prepared_dir,
        artifacts_dir=args.artifacts_dir,
        generate_plots=not args.no_plots,
    )
    compact = {
        "selection_and_nfr02": summary["selection_and_nfr02"],
        "nfr07_check": summary["nfr07_check"],
        "test_metrics": {
            m: summary["models"][m]["test_metrics"] for m in MODEL_ORDER
        },
        "test_intervals": {
            m: {
                "picp_pct": summary["models"][m]["test_interval_metrics"]["picp_pct"],
                "mpiw": summary["models"][m]["test_interval_metrics"]["mpiw"],
            }
            for m in MODEL_ORDER
        },
        "figures_count": len(summary["figures"]),
    }
    print(json.dumps(compact, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
