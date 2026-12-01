"""Baseline evaluation, model training, and VAL_SELECT hyperparameter tuning (LAB3-03).

Strict data isolation:
- Reads ONLY ``train.csv`` and ``val_select.csv`` from ``ml/artifacts/prepared/``.
- NEVER reads ``val_cal.csv`` or ``test.csv``.
- Fits all trainable transformers and estimators strictly on ``TRAIN``.
- Evaluates the approved 26-configuration grid strictly on ``VAL_SELECT``.
- Persists the exact fitted best instance of each trained model family without refitting.

Run:
    python -m ml.train
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import platform
import time
import warnings
from pathlib import Path
from typing import Any

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
import sklearn
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestRegressor
from sklearn.linear_model import PoissonRegressor
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import FunctionTransformer, OneHotEncoder, StandardScaler

import generate_data
from ml.config import (
    CATEGORICAL_FEATURE_COLUMNS,
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_PREPARED_DIR,
    FEATURE_COLUMNS,
    MANIFEST_FILENAME,
    MODEL_MANIFEST_FILENAME,
    MODEL_MANIFEST_SCHEMA_VERSION,
    MODEL_SELECTION_FILENAME,
    NUMERIC_FEATURE_COLUMNS,
    SEED,
    SPLIT_FILENAMES,
    TARGET_COLUMN,
    TUNING_RESULTS_FILENAME,
)
from ml.metrics import (
    evaluate_predictions,
    postprocess_predictions,
    relative_improvement_pct,
)
from ml.persistence import load_verified_model

# Approved 26-configuration starter grid (docs/lab3/specification.md section 3.4).
POISSON_GRID: tuple[dict[str, Any], ...] = tuple(
    {
        "config_id": f"poisson_{idx:02d}",
        "alpha": alpha,
        "numeric_transform": transform,
        "max_iter": 500,
    }
    for idx, (transform, alpha) in enumerate(
        (
            (t, a)
            for t in ("raw", "log1p")
            for a in (1e-3, 1e-2, 1e-1)
        ),
        start=1,
    )
)

RANDOM_FOREST_GRID: tuple[dict[str, Any], ...] = tuple(
    {
        "config_id": f"rf_{idx:02d}",
        "n_estimators": 150,
        "max_depth": max_depth,
        "min_samples_leaf": min_samples_leaf,
        "max_features": max_features,
    }
    for idx, (max_depth, min_samples_leaf, max_features) in enumerate(
        (
            (md, msl, mf)
            for md in (8, 14)
            for msl in (5, 15)
            for mf in ("sqrt", 1.0)
        ),
        start=1,
    )
)

LIGHTGBM_GRID: tuple[dict[str, Any], ...] = tuple(
    {
        "config_id": f"lgbm_{idx:02d}",
        "objective": objective,
        "num_leaves": num_leaves,
        "min_child_samples": min_child_samples,
        "learning_rate": 0.05,
        "n_estimators": 1000,
        "early_stopping_rounds": 50,
    }
    for idx, (objective, num_leaves, min_child_samples) in enumerate(
        (
            (obj, nl, mcs)
            for obj in ("regression", "poisson", "regression_l1")
            for nl in (15, 31)
            for mcs in (20, 50)
        ),
        start=1,
    )
)

TIE_BREAKING_RULE = (
    "1) Lowest MAE on VAL_SELECT (tolerance 1e-12); "
    "2) Lowest RMSE on VAL_SELECT (tolerance 1e-12); "
    "3) Lowest WAPE on VAL_SELECT (None treated as +inf, tolerance 1e-12); "
    "4) Lowest train_time_sec; "
    "5) Lexicographical config_id."
)
METRIC_TIE_TOL = 1e-12

TUNING_CSV_COLUMNS: tuple[str, ...] = (
    "config_id",
    "model_id",
    "algorithm",
    "hyperparameters_json",
    "actual_iterations",
    "val_select_mae",
    "val_select_rmse",
    "val_select_wape",
    "train_time_sec",
    "status",
    "warnings",
    "error",
)


def extract_features_and_target(df: pd.DataFrame) -> tuple[pd.DataFrame, np.ndarray]:
    """Extract strictly ordered 5-feature matrix ``X`` and target array ``y``."""
    missing_features = [col for col in FEATURE_COLUMNS if col not in df.columns]
    if missing_features:
        raise ValueError(f"Missing required feature columns: {missing_features}")
    if TARGET_COLUMN not in df.columns:
        raise ValueError(f"Missing required target column: {TARGET_COLUMN}")

    X = df.loc[:, list(FEATURE_COLUMNS)].copy()
    for col in NUMERIC_FEATURE_COLUMNS:
        X[col] = X[col].astype(np.float64)
    for col in CATEGORICAL_FEATURE_COLUMNS:
        X[col] = X[col].astype(np.int64)

    if X.isna().any().any():
        raise ValueError("Feature matrix X contains NaN values")
    for col in FEATURE_COLUMNS:
        if not np.isfinite(X[col].to_numpy(dtype=np.float64)).all():
            raise ValueError(f"Feature column '{col}' contains non-finite values")
    if list(X.columns) != list(FEATURE_COLUMNS):
        raise ValueError(f"Feature column order mismatch: {list(X.columns)}")

    y = df[TARGET_COLUMN].to_numpy(dtype=np.float64)
    if not np.isfinite(y).all() or (y < 0.0).any():
        raise ValueError("Target column contains NaN, Inf, or negative values")
    return X, y


def load_train_and_val_select(
    prepared_dir: Path,
) -> tuple[pd.DataFrame, np.ndarray, pd.DataFrame, np.ndarray, dict[str, Any]]:
    """Load ONLY ``train.csv`` and ``val_select.csv`` after verifying manifest hashes.

    ``val_cal.csv`` and ``test.csv`` are never opened or read by this module.
    """
    prepared_dir = Path(prepared_dir)
    manifest_path = prepared_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"Prepared data manifest not found: {manifest_path}. "
            "Run 'python -m ml.prepare_data' first."
        )
    data_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if list(data_manifest.get("feature_columns", [])) != list(FEATURE_COLUMNS):
        raise ValueError(
            f"Manifest feature_columns mismatch: {data_manifest.get('feature_columns')}"
        )

    loaded_frames: dict[str, pd.DataFrame] = {}
    verified_hashes: dict[str, str] = {}
    for split_name in ("train", "val_select"):
        filename = SPLIT_FILENAMES[split_name]
        csv_path = prepared_dir / filename
        if not csv_path.is_file():
            raise FileNotFoundError(f"Required split file missing: {csv_path}")
        expected_sha = data_manifest["prepared_files"][filename]["sha256"]
        actual_sha = generate_data.sha256_file(csv_path)
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA-256 mismatch for {filename}: expected {expected_sha}, got {actual_sha}"
            )
        verified_hashes[split_name] = actual_sha
        loaded_frames[split_name] = pd.read_csv(csv_path)

    train_df = loaded_frames["train"]
    val_df = loaded_frames["val_select"]

    if "date" in train_df.columns and "date" in val_df.columns:
        if not str(train_df["date"].max()) < str(val_df["date"].min()):
            raise ValueError(
                f"Temporal ordering violated: max(train.date)={train_df['date'].max()} "
                f">= min(val_select.date)={val_df['date'].min()}"
            )

    X_train, y_train = extract_features_and_target(train_df)
    X_val, y_val = extract_features_and_target(val_df)

    data_info = {
        "data_manifest_sha256": generate_data.sha256_file(manifest_path),
        "used_splits": ["train", "val_select"],
        "unused_splits": ["val_cal", "test"],
        "train": {
            "file": SPLIT_FILENAMES["train"],
            "sha256": verified_hashes["train"],
            "n_rows": int(len(train_df)),
            "start_date": str(train_df["date"].min()) if "date" in train_df.columns else None,
            "end_date": str(train_df["date"].max()) if "date" in train_df.columns else None,
        },
        "val_select": {
            "file": SPLIT_FILENAMES["val_select"],
            "sha256": verified_hashes["val_select"],
            "n_rows": int(len(val_df)),
            "start_date": str(val_df["date"].min()) if "date" in val_df.columns else None,
            "end_date": str(val_df["date"].max()) if "date" in val_df.columns else None,
        },
    }
    return X_train, y_train, X_val, y_val, data_info


def predict_baseline(X: pd.DataFrame) -> np.ndarray:
    """Persistence baseline: next-day forecast equals ``lag1``."""
    if list(X.columns) != list(FEATURE_COLUMNS):
        raise ValueError(f"Expected feature columns {list(FEATURE_COLUMNS)}, got {list(X.columns)}")
    return postprocess_predictions(X["lag1"].to_numpy(dtype=np.float64))


def build_poisson_pipeline(
    *,
    alpha: float,
    numeric_transform: str,
    max_iter: int = 500,
) -> Pipeline:
    """Construct sklearn Pipeline for PoissonRegressor with model-specific preprocessing."""
    if numeric_transform == "log1p":
        num_pipe = Pipeline(
            steps=[
                ("log1p", FunctionTransformer(np.log1p, validate=False)),
                ("scaler", StandardScaler()),
            ]
        )
    elif numeric_transform == "raw":
        num_pipe = Pipeline(steps=[("scaler", StandardScaler())])
    else:
        raise ValueError(f"Unsupported numeric_transform: {numeric_transform!r}")

    preprocessor = ColumnTransformer(
        transformers=[
            ("numeric", num_pipe, list(NUMERIC_FEATURE_COLUMNS)),
            (
                "weekday",
                OneHotEncoder(
                    categories=[list(range(7))],
                    handle_unknown="error",
                    sparse_output=False,
                    dtype=np.float64,
                ),
                list(CATEGORICAL_FEATURE_COLUMNS),
            ),
        ],
        remainder="drop",
    )
    return Pipeline(
        steps=[
            ("preprocessor", preprocessor),
            ("regressor", PoissonRegressor(alpha=alpha, max_iter=max_iter, tol=1e-4)),
        ]
    )


def build_random_forest(
    *,
    n_estimators: int,
    max_depth: int,
    min_samples_leaf: int,
    max_features: str | float,
    seed: int = SEED,
) -> RandomForestRegressor:
    """Construct RandomForestRegressor without unnecessary feature scaling."""
    return RandomForestRegressor(
        n_estimators=n_estimators,
        max_depth=max_depth,
        min_samples_leaf=min_samples_leaf,
        max_features=max_features,
        random_state=seed,
        n_jobs=-1,
    )


def build_lightgbm(
    *,
    objective: str,
    num_leaves: int,
    min_child_samples: int,
    learning_rate: float,
    n_estimators: int,
    seed: int = SEED,
) -> lgb.LGBMRegressor:
    """Construct reproducible LGBMRegressor using native categorical handling for weekday."""
    return lgb.LGBMRegressor(
        objective=objective,
        metric="l1",
        num_leaves=num_leaves,
        min_child_samples=min_child_samples,
        learning_rate=learning_rate,
        n_estimators=n_estimators,
        random_state=seed,
        deterministic=True,
        force_col_wise=True,
        n_jobs=1,
        verbosity=-1,
    )


def _format_warnings(caught: list[warnings.WarningMessage]) -> list[str]:
    return [f"{w.category.__name__}: {w.message}" for w in caught]


def _selection_sort_key(entry: dict[str, Any]) -> tuple[float, float, float, float, str]:
    """Deterministic ranking key matching ``TIE_BREAKING_RULE``."""
    metrics = entry["val_select_metrics"]
    mae = float(metrics["mae"])
    rmse = float(metrics["rmse"])
    wape = math.inf if metrics["wape"] is None else float(metrics["wape"])
    # Quantize to METRIC_TIE_TOL so differences <= 1e-12 fall through to the next tie-breaker.
    mae_q = round(mae / METRIC_TIE_TOL)
    rmse_q = round(rmse / METRIC_TIE_TOL)
    wape_q = math.inf if math.isinf(wape) else round(wape / METRIC_TIE_TOL)
    return (
        float(mae_q),
        float(rmse_q),
        float(wape_q),
        float(entry["train_time_sec"]),
        str(entry["config_id"]),
    )


def select_best_entry(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Select the single best candidate from a non-empty list using ``TIE_BREAKING_RULE``."""
    valid = [e for e in entries if e["status"] == "ok"]
    if not valid:
        raise RuntimeError("No successfully evaluated configurations available for selection")
    return min(valid, key=_selection_sort_key)


def _fit_and_eval_config(
    *,
    model_id: str,
    algorithm: str,
    config: dict[str, Any],
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    X_val: pd.DataFrame,
    y_val: np.ndarray,
    seed: int = SEED,
) -> tuple[dict[str, Any], Any | None, np.ndarray | None]:
    """Fit one hyperparameter configuration strictly on TRAIN and score on VAL_SELECT."""
    config_id = str(config["config_id"])
    hyperparams = {k: v for k, v in config.items() if k != "config_id"}
    actual_iterations: int | None = None
    caught_warnings: list[str] = []

    t0 = time.perf_counter()
    try:
        with warnings.catch_warnings(record=True) as w_list:
            warnings.simplefilter("always")
            if model_id == "poisson":
                model = build_poisson_pipeline(
                    alpha=hyperparams["alpha"],
                    numeric_transform=hyperparams["numeric_transform"],
                    max_iter=hyperparams["max_iter"],
                )
                model.fit(X_train, y_train)
                raw_pred = model.predict(X_val)
            elif model_id == "random_forest":
                model = build_random_forest(
                    n_estimators=hyperparams["n_estimators"],
                    max_depth=hyperparams["max_depth"],
                    min_samples_leaf=hyperparams["min_samples_leaf"],
                    max_features=hyperparams["max_features"],
                    seed=seed,
                )
                model.fit(X_train, y_train)
                raw_pred = model.predict(X_val)
            elif model_id == "lightgbm":
                model = build_lightgbm(
                    objective=hyperparams["objective"],
                    num_leaves=hyperparams["num_leaves"],
                    min_child_samples=hyperparams["min_child_samples"],
                    learning_rate=hyperparams["learning_rate"],
                    n_estimators=hyperparams["n_estimators"],
                    seed=seed,
                )
                model.fit(
                    X_train,
                    y_train,
                    eval_X=(X_val,),
                    eval_y=(y_val,),
                    categorical_feature=list(CATEGORICAL_FEATURE_COLUMNS),
                    callbacks=[
                        lgb.early_stopping(
                            stopping_rounds=hyperparams["early_stopping_rounds"],
                            first_metric_only=True,
                            verbose=False,
                        )
                    ],
                )
                best_iter = getattr(model, "best_iteration_", None)
                actual_iterations = (
                    int(best_iter)
                    if best_iter is not None and int(best_iter) > 0
                    else int(hyperparams["n_estimators"])
                )
                raw_pred = model.predict(X_val)
            else:
                raise ValueError(f"Unknown model_id: {model_id!r}")
            caught_warnings = _format_warnings(w_list)

        train_time_sec = time.perf_counter() - t0
        preds = postprocess_predictions(raw_pred)
        metrics = evaluate_predictions(y_val, preds, apply_postprocess=False)

        entry = {
            "config_id": config_id,
            "model_id": model_id,
            "algorithm": algorithm,
            "hyperparameters": hyperparams,
            "actual_iterations": actual_iterations,
            "val_select_metrics": metrics,
            "train_time_sec": round(train_time_sec, 6),
            "status": "ok",
            "warnings": caught_warnings,
            "error": None,
        }
        return entry, model, preds
    except Exception as exc:
        train_time_sec = time.perf_counter() - t0
        entry = {
            "config_id": config_id,
            "model_id": model_id,
            "algorithm": algorithm,
            "hyperparameters": hyperparams,
            "actual_iterations": actual_iterations,
            "val_select_metrics": {"mae": None, "rmse": None, "wape": None},
            "train_time_sec": round(train_time_sec, 6),
            "status": "error",
            "warnings": caught_warnings,
            "error": f"{type(exc).__name__}: {exc}",
        }
        return entry, None, None


def _preprocessing_contract(model_id: str, hyperparams: dict[str, Any]) -> dict[str, Any]:
    """Document the exact preprocessing contract bundled with or expected by each model."""
    if model_id == "poisson":
        return {
            "embedded_in_artifact": True,
            "pipeline_steps": ["ColumnTransformer", "PoissonRegressor"],
            "numeric_features": list(NUMERIC_FEATURE_COLUMNS),
            "numeric_transform": hyperparams["numeric_transform"],
            "numeric_scaling": "StandardScaler(fitted_on=TRAIN)",
            "categorical_features": list(CATEGORICAL_FEATURE_COLUMNS),
            "categorical_encoding": "OneHotEncoder(categories=[0..6], handle_unknown='error')",
            "postprocessing": "max(0.0, y_hat)",
        }
    if model_id == "random_forest":
        return {
            "embedded_in_artifact": False,
            "numeric_features": list(NUMERIC_FEATURE_COLUMNS),
            "numeric_scaling": "none (tree-based scale invariant)",
            "categorical_features": list(CATEGORICAL_FEATURE_COLUMNS),
            "categorical_encoding": "integer 0..6",
            "postprocessing": "max(0.0, y_hat)",
        }
    if model_id == "lightgbm":
        return {
            "embedded_in_artifact": True,
            "numeric_features": list(NUMERIC_FEATURE_COLUMNS),
            "numeric_scaling": "none (tree-based scale invariant)",
            "categorical_features": list(CATEGORICAL_FEATURE_COLUMNS),
            "categorical_encoding": "LightGBM native categorical_feature=['weekday'] (int 0..6)",
            "postprocessing": "max(0.0, y_hat)",
        }
    raise ValueError(f"Unknown model_id: {model_id!r}")


def _write_tuning_csv(path: Path, entries: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(TUNING_CSV_COLUMNS)
        for e in entries:
            metrics = e["val_select_metrics"]
            writer.writerow(
                (
                    e["config_id"],
                    e["model_id"],
                    e["algorithm"],
                    json.dumps(e["hyperparameters"], sort_keys=True),
                    "" if e["actual_iterations"] is None else e["actual_iterations"],
                    "" if metrics["mae"] is None else f"{metrics['mae']:.9f}",
                    "" if metrics["rmse"] is None else f"{metrics['rmse']:.9f}",
                    "" if metrics["wape"] is None else f"{metrics['wape']:.9f}",
                    f"{e['train_time_sec']:.6f}",
                    e["status"],
                    " | ".join(e["warnings"]),
                    "" if e["error"] is None else e["error"],
                )
            )


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def run_training_pipeline(
    *,
    prepared_dir: Path = DEFAULT_PREPARED_DIR,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    poisson_grid: tuple[dict[str, Any], ...] = POISSON_GRID,
    rf_grid: tuple[dict[str, Any], ...] = RANDOM_FOREST_GRID,
    lgbm_grid: tuple[dict[str, Any], ...] = LIGHTGBM_GRID,
    seed: int = SEED,
) -> dict[str, Any]:
    """Run baseline + 3-model hyperparameter tuning strictly on TRAIN and VAL_SELECT.

    Persists the exact fitted best models (without refitting), verifies post-reload
    prediction equality, and writes ``tuning_results.csv``, ``model_selection.json``,
    and ``model_manifest.json``.
    """
    artifacts_dir = Path(artifacts_dir)
    models_dir = artifacts_dir / "models"
    models_dir.mkdir(parents=True, exist_ok=True)

    X_train, y_train, X_val, y_val, data_info = load_train_and_val_select(prepared_dir)

    # 1. Evaluate persistence baseline (lag1) on VAL_SELECT (no training).
    baseline_preds = predict_baseline(X_val)
    baseline_metrics = evaluate_predictions(y_val, baseline_preds, apply_postprocess=False)
    baseline_entry: dict[str, Any] = {
        "config_id": "baseline_persistence",
        "model_id": "baseline_persistence",
        "algorithm": "Persistence (lag1)",
        "hyperparameters": {},
        "actual_iterations": None,
        "val_select_metrics": baseline_metrics,
        "train_time_sec": 0.0,
        "status": "ok",
        "warnings": [],
        "error": None,
    }

    # 2. Tune the 3 ML families on VAL_SELECT, keeping the exact fitted best instance per family.
    family_specs: tuple[tuple[str, str, str, tuple[dict[str, Any], ...]], ...] = (
        ("poisson", "PoissonRegressor", "GLM", poisson_grid),
        ("random_forest", "RandomForestRegressor", "Bagging Tree Ensemble", rf_grid),
        ("lightgbm", "LGBMRegressor", "Gradient Boosted Trees", lgbm_grid),
    )

    all_tuning_entries: list[dict[str, Any]] = []
    best_by_family: dict[str, dict[str, Any]] = {}
    best_objects: dict[str, Any] = {}
    best_preds: dict[str, np.ndarray] = {}
    family_tuning_times: dict[str, float] = {}

    total_tuning_start = time.perf_counter()
    for model_id, algorithm, model_family, grid in family_specs:
        fam_start = time.perf_counter()
        fam_entries: list[dict[str, Any]] = []
        fam_best_entry: dict[str, Any] | None = None
        fam_best_obj: Any = None
        fam_best_pred: np.ndarray | None = None

        for cfg in grid:
            entry, fitted_model, preds = _fit_and_eval_config(
                model_id=model_id,
                algorithm=algorithm,
                config=cfg,
                X_train=X_train,
                y_train=y_train,
                X_val=X_val,
                y_val=y_val,
                seed=seed,
            )
            fam_entries.append(entry)
            all_tuning_entries.append(entry)

            if entry["status"] == "ok" and fitted_model is not None and preds is not None:
                if fam_best_entry is None or _selection_sort_key(entry) < _selection_sort_key(
                    fam_best_entry
                ):
                    fam_best_entry = entry
                    fam_best_obj = fitted_model
                    fam_best_pred = preds

        family_tuning_times[model_id] = round(time.perf_counter() - fam_start, 6)
        if fam_best_entry is None or fam_best_obj is None or fam_best_pred is None:
            raise RuntimeError(f"All configurations failed for model family '{model_id}'")

        fam_best_entry["model_family"] = model_family
        best_by_family[model_id] = fam_best_entry
        best_objects[model_id] = fam_best_obj
        best_preds[model_id] = fam_best_pred

    total_tuning_time_sec = round(time.perf_counter() - total_tuning_start, 6)

    # 3. Objective selection: best trained ML model vs best overall method (including baseline).
    trained_best_entries = [best_by_family[m] for m in ("poisson", "random_forest", "lightgbm")]
    best_trained_entry = select_best_entry(trained_best_entries)
    best_overall_entry = select_best_entry([baseline_entry] + trained_best_entries)
    baseline_outperformed = best_overall_entry["model_id"] == "baseline_persistence"

    baseline_mae = float(baseline_metrics["mae"])

    # 4. Persist exact fitted best models without refitting & verify post-reload predictions.
    manifest_models: dict[str, dict[str, Any]] = {}
    for model_id in ("poisson", "random_forest", "lightgbm"):
        entry = best_by_family[model_id]
        fitted_model = best_objects[model_id]
        preds_before = best_preds[model_id]

        artifact_rel = f"models/{model_id}_best.joblib"
        artifact_path = artifacts_dir / artifact_rel
        joblib.dump(fitted_model, artifact_path)

        model_sha256 = generate_data.sha256_file(artifact_path)
        size_bytes = int(artifact_path.stat().st_size)

        reloaded_model = load_verified_model(artifact_path, model_sha256)
        preds_after = postprocess_predictions(reloaded_model.predict(X_val))
        max_abs_diff = float(np.max(np.abs(preds_before - preds_after)))
        if not np.allclose(preds_before, preds_after, rtol=0.0, atol=1e-12):
            raise RuntimeError(
                f"Reloaded model '{model_id}' predictions diverged (max_abs_diff={max_abs_diff})"
            )

        manifest_models[model_id] = {
            "model_id": model_id,
            "config_id": entry["config_id"],
            "algorithm": entry["algorithm"],
            "model_family": entry["model_family"],
            "artifact_path": artifact_rel,
            "sha256": model_sha256,
            "size_bytes": size_bytes,
            "hyperparameters": entry["hyperparameters"],
            "actual_iterations": entry["actual_iterations"],
            "preprocessing_contract": _preprocessing_contract(model_id, entry["hyperparameters"]),
            "seed": seed,
            "train_time_sec": entry["train_time_sec"],
            "val_select_metrics": entry["val_select_metrics"],
            "relative_mae_improvement_vs_baseline_pct": relative_improvement_pct(
                baseline_mae, float(entry["val_select_metrics"]["mae"])
            ),
            "reload_verification": {
                "exact_match_within_1e_12": True,
                "max_abs_diff": max_abs_diff,
            },
            "warnings": entry["warnings"],
        }

    # 5. Write tuning_results.csv, model_selection.json, and model_manifest.json.
    _write_tuning_csv(artifacts_dir / TUNING_RESULTS_FILENAME, all_tuning_entries)

    environment = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "numpy": np.__version__,
        "pandas": pd.__version__,
        "scikit_learn": sklearn.__version__,
        "lightgbm": lgb.__version__,
        "joblib": joblib.__version__,
    }

    comparison_models = {
        "baseline_persistence": {
            "algorithm": baseline_entry["algorithm"],
            "config_id": baseline_entry["config_id"],
            "hyperparameters": {},
            "actual_iterations": None,
            "train_time_sec": 0.0,
            "val_select_metrics": baseline_metrics,
            "relative_mae_improvement_vs_baseline_pct": 0.0,
            "warnings": [],
        },
        **{
            model_id: {
                "algorithm": manifest_models[model_id]["algorithm"],
                "config_id": manifest_models[model_id]["config_id"],
                "hyperparameters": manifest_models[model_id]["hyperparameters"],
                "actual_iterations": manifest_models[model_id]["actual_iterations"],
                "train_time_sec": manifest_models[model_id]["train_time_sec"],
                "val_select_metrics": manifest_models[model_id]["val_select_metrics"],
                "relative_mae_improvement_vs_baseline_pct": manifest_models[model_id][
                    "relative_mae_improvement_vs_baseline_pct"
                ],
                "warnings": manifest_models[model_id]["warnings"],
            }
            for model_id in ("poisson", "random_forest", "lightgbm")
        },
    }

    model_selection = {
        "schema_version": MODEL_MANIFEST_SCHEMA_VERSION,
        "seed": seed,
        "feature_columns": list(FEATURE_COLUMNS),
        "target_column": TARGET_COLUMN,
        "tie_breaking_rule": TIE_BREAKING_RULE,
        "total_configurations_evaluated": len(all_tuning_entries),
        "data_isolation": data_info,
        "timing": {
            "total_tuning_time_sec": total_tuning_time_sec,
            "family_tuning_time_sec": family_tuning_times,
            "best_model_train_time_sec": {
                m: manifest_models[m]["train_time_sec"]
                for m in ("poisson", "random_forest", "lightgbm")
            },
        },
        "models": comparison_models,
        "best_overall_method": best_overall_entry["model_id"],
        "best_trained_model": best_trained_entry["model_id"],
        "baseline_outperformed": baseline_outperformed,
        "best_trained_mae_improvement_vs_baseline_pct": relative_improvement_pct(
            baseline_mae, float(best_trained_entry["val_select_metrics"]["mae"])
        ),
        "nfr02_status": "pending_test_evaluation",
    }
    _write_json(artifacts_dir / MODEL_SELECTION_FILENAME, model_selection)

    model_manifest = {
        "schema_version": MODEL_MANIFEST_SCHEMA_VERSION,
        "seed": seed,
        "feature_columns": list(FEATURE_COLUMNS),
        "target_column": TARGET_COLUMN,
        "postprocessing": "max(0.0, y_hat)",
        "tie_breaking_rule": TIE_BREAKING_RULE,
        "training_data": data_info,
        "environment": environment,
        "baseline_val_select": baseline_metrics,
        "best_overall_method": best_overall_entry["model_id"],
        "selected_model_id": best_trained_entry["model_id"],
        "baseline_outperformed": baseline_outperformed,
        "nfr02_status": "pending_test_evaluation",
        "models": manifest_models,
    }
    _write_json(artifacts_dir / MODEL_MANIFEST_FILENAME, model_manifest)

    return {
        "model_selection": model_selection,
        "model_manifest": model_manifest,
    }


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for ``python -m ml.train``."""
    parser = argparse.ArgumentParser(
        description="Train Poisson, RandomForest, and LightGBM on TRAIN and select on VAL_SELECT."
    )
    parser.add_argument(
        "--prepared-dir",
        type=Path,
        default=DEFAULT_PREPARED_DIR,
        help="Directory containing prepared CSVs and data_manifest.json.",
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=DEFAULT_ARTIFACTS_DIR,
        help="Directory where models, tuning_results.csv, model_selection.json, and model_manifest.json are saved.",
    )
    args = parser.parse_args(argv)
    result = run_training_pipeline(
        prepared_dir=args.prepared_dir,
        artifacts_dir=args.artifacts_dir,
    )
    print(json.dumps(result["model_selection"], ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
