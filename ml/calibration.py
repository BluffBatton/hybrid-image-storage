"""Stratified split-residual order-statistic interval calibration on VAL_CAL (LAB3-04).

Pre-registered rules (docs/lab3/specification.md section 3.4):
- Strata by predicted demand:
    S0: [0.0, 0.5)
    S1: [0.5, 5.0)
    S2: [5.0, +inf)
- Exact order statistic of sorted non-negative absolute residuals:
    k = min(n, ceil(nominal_coverage * (n + 1)))  (1-based rank, no linear interpolation)
- Minimum stratum size: MIN_STRATUM_SIZE = 30
- Deterministic fallback:
    - S2 with n < 30 -> S1 union S2 if (n1 + n2) >= 30 else global VAL_CAL
    - S0 or S1 with n < 30 -> global VAL_CAL
- Prediction interval:
    lower = max(0.0, y_pred - q_s)
    upper = y_pred + q_s
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from numpy.typing import ArrayLike

from ml.config import MIN_STRATUM_SIZE, NOMINAL_COVERAGE
from ml.metrics import postprocess_predictions, validate_targets

CALIBRATION_ALGORITHM_VERSION = "stratified_order_statistic_v1"
STRATUM_ORDER: tuple[str, ...] = ("S0", "S1", "S2")
STRATUM_DEFINITIONS: dict[str, str] = {
    "S0": "[0.0, 0.5)",
    "S1": "[0.5, 5.0)",
    "S2": "[5.0, +inf)",
}


def assign_stratum_ids(y_pred: ArrayLike) -> np.ndarray:
    """Assign each non-negative prediction to pre-registered demand stratum S0/S1/S2."""
    return _strata_for_predictions(postprocess_predictions(y_pred))


def _strata_for_predictions(preds: np.ndarray) -> np.ndarray:
    """Classify already validated, non-negative counts without clipping again."""
    strata = np.empty(preds.shape, dtype=object)
    strata[preds < 0.5] = "S0"
    strata[(preds >= 0.5) & (preds < 5.0)] = "S1"
    strata[preds >= 5.0] = "S2"
    return strata


def order_statistic_quantile(
    residuals: ArrayLike,
    nominal_coverage: float = NOMINAL_COVERAGE,
) -> tuple[float, int]:
    """Compute exact order statistic r_(k) with 1-based rank k = min(n, ceil(alpha * (n + 1))).

    Avoids continuous interpolation ambiguity across NumPy versions.
    """
    arr = np.asarray(residuals, dtype=np.float64)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError("residuals must be a non-empty 1D array")
    if not np.isfinite(arr).all() or (arr < 0.0).any():
        raise ValueError("residuals must be finite and non-negative")
    if not (0.0 < nominal_coverage <= 1.0):
        raise ValueError(f"nominal_coverage must be in (0, 1], got {nominal_coverage}")

    n = int(arr.size)
    rank_k = min(n, math.ceil(nominal_coverage * (n + 1)))
    rank_k = max(1, rank_k)
    sorted_res = np.sort(arr)
    return float(sorted_res[rank_k - 1]), int(rank_k)


def calibrate_stratified_residuals(
    y_true: ArrayLike,
    y_pred: ArrayLike,
    *,
    nominal_coverage: float = NOMINAL_COVERAGE,
    min_stratum_size: int = MIN_STRATUM_SIZE,
) -> dict[str, Any]:
    """Calibrate stratified nominal prediction intervals strictly on VAL_CAL residuals."""
    yt = validate_targets(y_true)
    yp = postprocess_predictions(y_pred)
    if yt.shape != yp.shape:
        raise ValueError(f"Shape mismatch: y_true {yt.shape} vs y_pred {yp.shape}")
    if min_stratum_size < 1:
        raise ValueError(f"min_stratum_size must be >= 1, got {min_stratum_size}")

    residuals = np.abs(yt - yp)
    stratum_ids = _strata_for_predictions(yp)

    global_q, global_k = order_statistic_quantile(residuals, nominal_coverage=nominal_coverage)
    global_n = int(residuals.size)

    mask_s0 = stratum_ids == "S0"
    mask_s1 = stratum_ids == "S1"
    mask_s2 = stratum_ids == "S2"
    res_by_stratum = {
        "S0": residuals[mask_s0],
        "S1": residuals[mask_s1],
        "S2": residuals[mask_s2],
    }
    res_s1_union_s2 = residuals[mask_s1 | mask_s2]

    strata_result: dict[str, dict[str, Any]] = {}
    for name in STRATUM_ORDER:
        raw_res = res_by_stratum[name]
        raw_n = int(raw_res.size)

        if raw_n >= min_stratum_size:
            q_val, rank_k = order_statistic_quantile(raw_res, nominal_coverage=nominal_coverage)
            effective_source = name
            effective_n = raw_n
            fallback_applied = False
        elif name == "S2" and int(res_s1_union_s2.size) >= min_stratum_size:
            q_val, rank_k = order_statistic_quantile(
                res_s1_union_s2, nominal_coverage=nominal_coverage
            )
            effective_source = "S1_union_S2"
            effective_n = int(res_s1_union_s2.size)
            fallback_applied = True
        else:
            q_val = global_q
            rank_k = global_k
            effective_source = "global_val_cal"
            effective_n = global_n
            fallback_applied = True

        strata_result[name] = {
            "definition": STRATUM_DEFINITIONS[name],
            "raw_count": raw_n,
            "effective_count": effective_n,
            "effective_source": effective_source,
            "fallback_applied": fallback_applied,
            "rank_k": rank_k,
            "quantile": q_val,
        }

    return {
        "calibration_algorithm_version": CALIBRATION_ALGORITHM_VERSION,
        "nominal_coverage": float(nominal_coverage),
        "min_stratum_size": int(min_stratum_size),
        "global_n": global_n,
        "global_rank_k": global_k,
        "global_quantile": global_q,
        "strata": strata_result,
    }


def apply_prediction_intervals(
    y_pred: ArrayLike,
    calibration: dict[str, Any],
) -> tuple[np.ndarray, np.ndarray]:
    """Apply frozen VAL_CAL quantiles to produce non-negative [lower, upper] bounds."""
    _, lower, upper = intervals_with_strata(postprocess_predictions(y_pred), calibration)
    return lower, upper


def intervals_with_strata(
    preds: np.ndarray, calibration: dict[str, Any]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Use the same stratum for the reported label and radius of each postprocessed prediction."""
    stratum_ids = _strata_for_predictions(preds)
    strata = calibration["strata"]

    radii = np.empty(preds.shape, dtype=np.float64)
    for name in STRATUM_ORDER:
        radii[stratum_ids == name] = float(strata[name]["quantile"])

    lower = np.maximum(0.0, preds - radii)
    upper = preds + radii
    return stratum_ids, lower, upper


def evaluate_intervals(
    y_true: ArrayLike,
    y_pred: ArrayLike,
    lower: ArrayLike,
    upper: ArrayLike,
) -> dict[str, Any]:
    """Compute overall and per-stratum PICP (inclusive boundaries) and MPIW."""
    yt = validate_targets(y_true)
    yp = postprocess_predictions(y_pred)
    lo = np.asarray(lower, dtype=np.float64)
    hi = np.asarray(upper, dtype=np.float64)
    if not (yt.shape == yp.shape == lo.shape == hi.shape):
        raise ValueError("Shape mismatch among y_true, y_pred, lower, and upper")
    if not (np.isfinite(lo).all() and np.isfinite(hi).all()):
        raise ValueError("Interval bounds contain NaN or Inf")
    if (lo < 0.0).any() or (hi < lo).any():
        raise ValueError("Invalid interval bounds: require 0 <= lower <= upper")

    inside = (yt >= lo) & (yt <= hi)
    widths = hi - lo
    overall_picp = float(np.mean(inside))
    overall_mpiw = float(np.mean(widths))

    stratum_ids = _strata_for_predictions(yp)
    by_stratum: dict[str, dict[str, Any]] = {}
    for name in STRATUM_ORDER:
        mask = stratum_ids == name
        n_s = int(np.sum(mask))
        if n_s == 0:
            by_stratum[name] = {
                "n_rows": 0,
                "picp": None,
                "picp_pct": None,
                "mpiw": None,
            }
        else:
            s_picp = float(np.mean(inside[mask]))
            by_stratum[name] = {
                "n_rows": n_s,
                "picp": s_picp,
                "picp_pct": s_picp * 100.0,
                "mpiw": float(np.mean(widths[mask])),
            }

    return {
        "n_rows": int(yt.size),
        "picp": overall_picp,
        "picp_pct": overall_picp * 100.0,
        "mpiw": overall_mpiw,
        "by_stratum": by_stratum,
    }
