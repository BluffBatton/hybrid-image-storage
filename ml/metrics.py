"""Regression metrics and prediction post-processing for demand forecasting.

Metrics:
- MAE (Mean Absolute Error)
- RMSE (Root Mean Squared Error)
- WAPE (Weighted Absolute Percentage Error, in percent; returns None if sum(y_true) == 0)

MAPE is intentionally omitted because ~69.3% of daily target counts are zero.
Predictions are never rounded prior to metric evaluation.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import ArrayLike


def validate_targets(y_true: ArrayLike) -> np.ndarray:
    """Validate target counts as a non-empty 1D finite non-negative float64 array."""
    arr = np.asarray(y_true, dtype=np.float64)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError(f"y_true must be a non-empty 1D array, got shape {arr.shape}")
    if not np.isfinite(arr).all():
        raise ValueError("y_true contains NaN or infinite values")
    if (arr < 0.0).any():
        raise ValueError("y_true contains negative target counts")
    return arr


def postprocess_predictions(y_pred: ArrayLike) -> np.ndarray:
    """Validate finiteness and clip raw model outputs to non-negative real counts.

    Consistent post-processing ``max(0.0, y_hat)`` is applied identically across
    validation selection, test evaluation, and runtime inference without rounding.
    """
    arr = np.asarray(y_pred, dtype=np.float64)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError(f"y_pred must be a non-empty 1D array, got shape {arr.shape}")
    if not np.isfinite(arr).all():
        raise ValueError("y_pred contains NaN or infinite values")
    return np.maximum(0.0, arr)


def _validate_pair(
    y_true: ArrayLike,
    y_pred: ArrayLike,
    *,
    apply_postprocess: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    yt = validate_targets(y_true)
    if apply_postprocess:
        yp = postprocess_predictions(y_pred)
    else:
        yp = np.asarray(y_pred, dtype=np.float64)
        if yp.ndim != 1 or yp.size == 0:
            raise ValueError(f"y_pred must be a non-empty 1D array, got shape {yp.shape}")
        if not np.isfinite(yp).all():
            raise ValueError("y_pred contains NaN or infinite values")
    if yt.shape != yp.shape:
        raise ValueError(f"Shape mismatch: y_true {yt.shape} vs y_pred {yp.shape}")
    return yt, yp


def compute_mae(
    y_true: ArrayLike,
    y_pred: ArrayLike,
    *,
    apply_postprocess: bool = True,
) -> float:
    """Compute Mean Absolute Error without rounding predictions."""
    yt, yp = _validate_pair(y_true, y_pred, apply_postprocess=apply_postprocess)
    return float(np.mean(np.abs(yt - yp)))


def compute_rmse(
    y_true: ArrayLike,
    y_pred: ArrayLike,
    *,
    apply_postprocess: bool = True,
) -> float:
    """Compute Root Mean Squared Error without rounding predictions."""
    yt, yp = _validate_pair(y_true, y_pred, apply_postprocess=apply_postprocess)
    return float(np.sqrt(np.mean((yt - yp) ** 2)))


def compute_wape(
    y_true: ArrayLike,
    y_pred: ArrayLike,
    *,
    apply_postprocess: bool = True,
) -> float | None:
    """Compute Weighted Absolute Percentage Error (%) = 100 * sum(|y - y_hat|) / sum(y).

    Returns ``None`` when ``sum(y_true) == 0`` instead of fabricating a value.
    """
    yt, yp = _validate_pair(y_true, y_pred, apply_postprocess=apply_postprocess)
    total_actual = float(np.sum(yt))
    if total_actual == 0.0:
        return None
    total_abs_error = float(np.sum(np.abs(yt - yp)))
    return float((total_abs_error / total_actual) * 100.0)


def evaluate_predictions(
    y_true: ArrayLike,
    y_pred: ArrayLike,
    *,
    apply_postprocess: bool = True,
) -> dict[str, float | None]:
    """Compute MAE, RMSE, and WAPE (%) on a validated prediction vector."""
    yt, yp = _validate_pair(y_true, y_pred, apply_postprocess=apply_postprocess)
    abs_err = np.abs(yt - yp)
    total_actual = float(np.sum(yt))
    wape = None if total_actual == 0.0 else float((np.sum(abs_err) / total_actual) * 100.0)
    return {
        "mae": float(np.mean(abs_err)),
        "rmse": float(np.sqrt(np.mean((yt - yp) ** 2))),
        "wape": wape,
    }


def relative_improvement_pct(baseline_mae: float, model_mae: float) -> float | None:
    """Compute relative MAE reduction (%) vs baseline: 100 * (baseline - model) / baseline.

    Positive values indicate lower error than baseline; negative values indicate worse error.
    Returns ``None`` if ``baseline_mae <= 0``.
    """
    if not (np.isfinite(baseline_mae) and np.isfinite(model_mae)) or baseline_mae <= 0.0:
        return None
    return float(((baseline_mae - model_mae) / baseline_mae) * 100.0)
