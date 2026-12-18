"""Production inference, input validation, intervals, and native TreeSHAP (LAB3-05).

Design principles (KISS / DRY / SoC):
- Loads the verified model and frozen VAL_CAL calibration ONCE per DemandForecaster instance.
- Strictly validates the 5-feature contract from ``ml/config.py`` without arbitrary upper caps.
- Reuses ``postprocess_predictions`` (ml/metrics.py) and ``apply_prediction_intervals``
  (ml/calibration.py) without duplicating constants or recalibrating.
- Computes individual SHAP explanations directly via LightGBM native ``pred_contrib=True``
  (no runtime ``shap`` package import), verifying exact additivity against ``raw_prediction``
  before clipping.
- Does NOT perform rounding, blockchain scaling, or emit fake txHash/cache/registry fields.
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ml.calibration import apply_prediction_intervals, assign_stratum_ids
from ml.config import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_TRUSTED_MANIFEST_PATH,
    FEATURE_COLUMNS,
    WEEKDAY_MAX,
    WEEKDAY_MIN,
)
from ml.metrics import postprocess_predictions
from ml.persistence import load_trusted_bundle

_INTEGER_FEATURES: frozenset[str] = frozenset(("lag1", "lag2", "lag7", "weekday"))
_EXPECTED_FEATURE_SET: frozenset[str] = frozenset(FEATURE_COLUMNS)
# Exact IEEE-754 float64 integer precision ceiling (not a domain popularity cap).
MAX_EXACT_FLOAT64_INT = 2**53
SHAP_ADDITIVITY_TOL = 1e-5


class FeatureValidationError(ValueError):
    """Raised when input feature vectors violate schema, type, or domain constraints."""


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, (bool, np.bool_)):
        raise FeatureValidationError(f"Feature '{name}' must be an integer, not bool: {value!r}")
    if not isinstance(value, (int, np.integer)):
        raise FeatureValidationError(
            f"Feature '{name}' must be an integer, got {type(value).__name__}: {value!r}"
        )
    int_val = int(value)
    if int_val < 0:
        raise FeatureValidationError(f"Feature '{name}' must be >= 0, got {int_val}")
    if int_val > MAX_EXACT_FLOAT64_INT:
        raise FeatureValidationError(
            f"Feature '{name}' exceeds exact float64 integer precision ({MAX_EXACT_FLOAT64_INT}): {int_val}"
        )
    return int_val


def _validate_weekday(value: Any) -> int:
    weekday = _validate_non_negative_int(value, "weekday")
    if not (WEEKDAY_MIN <= weekday <= WEEKDAY_MAX):
        raise FeatureValidationError(
            f"Feature 'weekday' must be an integer in [{WEEKDAY_MIN}, {WEEKDAY_MAX}], got {weekday}"
        )
    return weekday


def _validate_non_negative_float(value: Any, name: str) -> float:
    if isinstance(value, (bool, np.bool_)):
        raise FeatureValidationError(f"Feature '{name}' must be numeric, not bool: {value!r}")
    if isinstance(value, (complex, np.complexfloating)):
        raise FeatureValidationError(
            f"Feature '{name}' must be a real number, not complex: {value!r}"
        )
    if not isinstance(value, (int, float, np.integer, np.floating)):
        raise FeatureValidationError(
            f"Feature '{name}' must be a finite number, got {type(value).__name__}: {value!r}"
        )
    if isinstance(value, (int, np.integer)) and int(value) > MAX_EXACT_FLOAT64_INT:
        raise FeatureValidationError(
            f"Feature '{name}' integer exceeds exact float64 precision ({MAX_EXACT_FLOAT64_INT}): {value}"
        )
    try:
        fval = float(value)
    except OverflowError as exc:
        raise FeatureValidationError(
            f"Feature '{name}' cannot be represented as float64: {value!r}"
        ) from exc
    if not math.isfinite(fval):
        raise FeatureValidationError(f"Feature '{name}' must be finite (not NaN/Inf), got {value!r}")
    if fval < 0.0:
        raise FeatureValidationError(f"Feature '{name}' must be >= 0, got {fval}")
    return fval


def features_equal(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Compare integer lags and weekday after conversion and allow a 1e-12 error in mean7."""
    try:
        return (
            int(a["lag1"]) == int(b["lag1"])
            and int(a["lag2"]) == int(b["lag2"])
            and int(a["lag7"]) == int(b["lag7"])
            and int(a["weekday"]) == int(b["weekday"])
            and abs(float(a["mean7"]) - float(b["mean7"])) <= 1e-12
        )
    except (KeyError, TypeError, ValueError):
        return False


def validate_feature_record(record: Mapping[str, Any]) -> dict[str, int | float]:
    """Validate a single 5-feature mapping strictly against ``FEATURE_COLUMNS``."""
    if not isinstance(record, Mapping):
        raise FeatureValidationError(
            f"Feature record must be a mapping, got {type(record).__name__}"
        )

    keys = set(record.keys())
    missing = [col for col in FEATURE_COLUMNS if col not in keys]
    if missing:
        raise FeatureValidationError(f"Missing required feature(s): {missing}")
    unknown = sorted(str(k) for k in keys - _EXPECTED_FEATURE_SET)
    if unknown:
        raise FeatureValidationError(f"Unknown or forbidden feature(s): {unknown}")

    lag1 = _validate_non_negative_int(record["lag1"], "lag1")
    lag2 = _validate_non_negative_int(record["lag2"], "lag2")
    lag7 = _validate_non_negative_int(record["lag7"], "lag7")
    mean7 = _validate_non_negative_float(record["mean7"], "mean7")
    weekday = _validate_weekday(record["weekday"])

    return {
        "lag1": lag1,
        "lag2": lag2,
        "lag7": lag7,
        "mean7": mean7,
        "weekday": weekday,
    }


def validate_feature_batch(
    records: Sequence[Mapping[str, Any]] | pd.DataFrame,
) -> tuple[pd.DataFrame, list[dict[str, int | float]]]:
    """Validate a non-empty batch of feature records or a DataFrame into ordered ``X``."""
    if isinstance(records, pd.DataFrame):
        if records.empty:
            raise FeatureValidationError("Input DataFrame must not be empty")
        cols = list(records.columns)
        col_set = set(cols)
        missing = [c for c in FEATURE_COLUMNS if c not in col_set]
        if missing:
            raise FeatureValidationError(f"Missing required column(s): {missing}")
        unknown = sorted(str(c) for c in col_set - _EXPECTED_FEATURE_SET)
        if unknown:
            raise FeatureValidationError(f"Unknown or forbidden column(s): {unknown}")
        if len(cols) != len(col_set):
            raise FeatureValidationError("Duplicate columns detected in input DataFrame")

        validated_cols: dict[str, np.ndarray] = {}
        for col in _INTEGER_FEATURES:
            series = records[col]
            if pd.api.types.is_bool_dtype(series):
                raise FeatureValidationError(f"Column '{col}' must be integer, not bool")
            if pd.api.types.is_complex_dtype(series):
                raise FeatureValidationError(f"Column '{col}' must be integer, not complex")
            if series.isna().any():
                raise FeatureValidationError(f"Column '{col}' contains NaN/missing values")

            if pd.api.types.is_integer_dtype(series):
                arr = series.to_numpy()
                if (arr < 0).any():
                    raise FeatureValidationError(f"Column '{col}' contains negative values")
                if (arr > MAX_EXACT_FLOAT64_INT).any():
                    raise FeatureValidationError(
                        f"Column '{col}' contains integers exceeding exact float64 precision ({MAX_EXACT_FLOAT64_INT})"
                    )
                if col == "weekday" and ((arr < WEEKDAY_MIN).any() or (arr > WEEKDAY_MAX).any()):
                    raise FeatureValidationError(
                        f"Column 'weekday' contains values outside [{WEEKDAY_MIN}, {WEEKDAY_MAX}]"
                    )
                validated_cols[col] = arr.astype(np.int64 if col == "weekday" else np.float64)
            else:
                # Object/mixed/float columns use the exact same elementwise contract as validate_feature_record.
                if col == "weekday":
                    vals = [_validate_weekday(v) for v in series.tolist()]
                    validated_cols[col] = np.array(vals, dtype=np.int64)
                else:
                    vals = [_validate_non_negative_int(v, col) for v in series.tolist()]
                    validated_cols[col] = np.array(vals, dtype=np.float64)

        mean7_series = records["mean7"]
        if pd.api.types.is_bool_dtype(mean7_series):
            raise FeatureValidationError("Column 'mean7' must be numeric, not bool")
        if pd.api.types.is_complex_dtype(mean7_series):
            raise FeatureValidationError("Column 'mean7' must be a real number, not complex")
        if mean7_series.isna().any():
            raise FeatureValidationError("Column 'mean7' contains NaN/missing values")

        if pd.api.types.is_float_dtype(mean7_series):
            m_arr = mean7_series.to_numpy(dtype=np.float64)
            if not np.isfinite(m_arr).all() or (m_arr < 0.0).any():
                raise FeatureValidationError("Column 'mean7' contains NaN, Inf, or negative values")
            validated_cols["mean7"] = m_arr
        elif pd.api.types.is_integer_dtype(mean7_series):
            m_int = mean7_series.to_numpy()
            if (m_int < 0).any():
                raise FeatureValidationError("Column 'mean7' contains negative values")
            if (m_int > MAX_EXACT_FLOAT64_INT).any():
                raise FeatureValidationError(
                    f"Column 'mean7' contains integers exceeding exact float64 precision ({MAX_EXACT_FLOAT64_INT})"
                )
            validated_cols["mean7"] = m_int.astype(np.float64)
        else:
            vals_m = [_validate_non_negative_float(v, "mean7") for v in mean7_series.tolist()]
            validated_cols["mean7"] = np.array(vals_m, dtype=np.float64)

        X = pd.DataFrame(
            {col: validated_cols[col] for col in FEATURE_COLUMNS},
            columns=list(FEATURE_COLUMNS),
        )
        normalized_records = [
            {
                "lag1": int(r[0]),
                "lag2": int(r[1]),
                "lag7": int(r[2]),
                "mean7": float(r[3]),
                "weekday": int(r[4]),
            }
            for r in X.itertuples(index=False, name=None)
        ]
        return X, normalized_records

    if isinstance(records, (str, bytes, Mapping)) or not isinstance(records, Sequence):
        raise FeatureValidationError(
            "Batch input must be a sequence of feature mappings or a pandas DataFrame"
        )
    if len(records) == 0:
        raise FeatureValidationError("Batch input must not be empty")

    normalized_records = [validate_feature_record(item) for item in records]
    X = pd.DataFrame(
        {
            "lag1": np.array([r["lag1"] for r in normalized_records], dtype=np.float64),
            "lag2": np.array([r["lag2"] for r in normalized_records], dtype=np.float64),
            "lag7": np.array([r["lag7"] for r in normalized_records], dtype=np.float64),
            "mean7": np.array([r["mean7"] for r in normalized_records], dtype=np.float64),
            "weekday": np.array([r["weekday"] for r in normalized_records], dtype=np.int64),
        },
        columns=list(FEATURE_COLUMNS),
    )
    return X, normalized_records


class DemandForecaster:
    """Reusable verified production forecaster for next-day image access demand.

    Loads the approved frozen model and calibration bundle ONCE at initialization.
    """

    def __init__(self, bundle: dict[str, Any]) -> None:
        self._model = bundle["model"]
        self._model_id: str = bundle["model_id"]
        self._config_id: str = bundle["config_id"]
        self._algorithm: str = bundle["algorithm"]
        self._model_sha256: str = bundle["model_sha256"]
        self._model_manifest_sha256: str = bundle["model_manifest_sha256"]
        self._calibration_sha256: str = bundle["calibration_sha256"]
        self._val_cal_sha256: str = bundle["val_cal_sha256"]
        self._nominal_coverage: float = float(bundle["nominal_coverage"])
        self._model_calibration: dict[str, Any] = bundle["model_calibration"]

    @classmethod
    def from_trusted_artifacts(
        cls,
        *,
        artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
        trusted_manifest_path: Path = DEFAULT_TRUSTED_MANIFEST_PATH,
    ) -> DemandForecaster:
        """Verify trusted digests and load model + calibration once."""
        bundle = load_trusted_bundle(
            artifacts_dir=artifacts_dir,
            trusted_manifest_path=trusted_manifest_path,
        )
        return cls(bundle)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def config_id(self) -> str:
        return self._config_id

    @property
    def algorithm(self) -> str:
        return self._algorithm

    @property
    def model_sha256(self) -> str:
        return self._model_sha256

    @property
    def model_version_bytes32(self) -> bytes:
        """Return the 32-byte raw SHA-256 model digest for CacheAuditRegistry.publishAudit."""
        return bytes.fromhex(self._model_sha256)

    @property
    def nominal_coverage(self) -> float:
        return self._nominal_coverage

    @property
    def val_cal_sha256(self) -> str:
        return self._val_cal_sha256

    @property
    def feature_columns(self) -> tuple[str, ...]:
        return FEATURE_COLUMNS

    def _predict_dataframe(
        self,
        X: pd.DataFrame,
        normalized_records: list[dict[str, int | float]],
        *,
        include_interval: bool,
        include_shap: bool,
    ) -> list[dict[str, Any]]:
        raw_preds = np.asarray(self._model.predict(X), dtype=np.float64)
        if not np.isfinite(raw_preds).all():
            raise RuntimeError("Model produced NaN or Inf predictions")
        preds = postprocess_predictions(raw_preds)

        strata: np.ndarray | None = None
        lowers: np.ndarray | None = None
        uppers: np.ndarray | None = None
        if include_interval:
            strata = assign_stratum_ids(preds)
            lowers, uppers = apply_prediction_intervals(preds, self._model_calibration)
            if not (np.isfinite(lowers).all() and np.isfinite(uppers).all()):
                raise RuntimeError("Prediction interval bounds contain NaN or Inf values")

        shap_vals: np.ndarray | None = None
        base_vals: np.ndarray | None = None
        add_errors: np.ndarray | None = None
        if include_shap:
            contrib = np.asarray(self._model.predict(X, pred_contrib=True), dtype=np.float64)
            if contrib.shape != (len(X), len(FEATURE_COLUMNS) + 1):
                raise RuntimeError(f"Unexpected pred_contrib shape: {contrib.shape}")
            if not np.isfinite(contrib).all():
                raise RuntimeError("Model produced NaN or Inf SHAP contributions or base value")
            shap_vals = contrib[:, : len(FEATURE_COLUMNS)]
            base_vals = contrib[:, len(FEATURE_COLUMNS)]
            reconstructed = base_vals + np.sum(shap_vals, axis=1)
            add_errors = np.abs(reconstructed - raw_preds)
            if not np.isfinite(add_errors).all():
                raise RuntimeError("SHAP additivity error contains NaN or Inf values")
            max_err = float(np.max(add_errors))
            if max_err >= SHAP_ADDITIVITY_TOL:
                raise RuntimeError(
                    f"Individual SHAP additivity check failed: max_abs_error={max_err} >= {SHAP_ADDITIVITY_TOL}"
                )

        outputs: list[dict[str, Any]] = []
        for idx in range(len(X)):
            raw_v = float(raw_preds[idx])
            pred_v = float(preds[idx])
            item: dict[str, Any] = {
                "model_id": self._model_id,
                "config_id": self._config_id,
                "model_sha256": self._model_sha256,
                "raw_prediction": raw_v,
                "prediction": pred_v,
                "clipped_to_zero": bool(raw_v < 0.0),
                "feature_values": dict(normalized_records[idx]),
            }
            if include_interval and lowers is not None and uppers is not None and strata is not None:
                item["lower"] = float(lowers[idx])
                item["upper"] = float(uppers[idx])
                item["nominal_coverage"] = self._nominal_coverage
                item["stratum"] = str(strata[idx])

            if include_shap and shap_vals is not None and base_vals is not None and add_errors is not None:
                item["shap_base_value"] = float(base_vals[idx])
                item["shap_additivity_error"] = float(add_errors[idx])
                item["shap_contributions"] = [
                    {
                        "feature": col,
                        "value": normalized_records[idx][col],
                        "shap_value": float(shap_vals[idx, feat_idx]),
                        "abs_shap_value": float(abs(shap_vals[idx, feat_idx])),
                        "direction": (
                            "positive"
                            if shap_vals[idx, feat_idx] > 0.0
                            else ("negative" if shap_vals[idx, feat_idx] < 0.0 else "neutral")
                        ),
                    }
                    for feat_idx, col in enumerate(FEATURE_COLUMNS)
                ]
            outputs.append(item)
        return outputs

    def predict_one(
        self,
        features: Mapping[str, Any],
        *,
        include_interval: bool = True,
        include_shap: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate a single 5-feature mapping and return prediction, interval, and SHAP."""
        X, normalized = validate_feature_batch([features])
        result = self._predict_dataframe(
            X,
            normalized,
            include_interval=include_interval,
            include_shap=include_shap,
        )[0]
        if metadata is not None:
            result["metadata"] = dict(metadata)
        return result

    def predict_batch(
        self,
        records: Sequence[Mapping[str, Any]] | pd.DataFrame,
        *,
        include_interval: bool = True,
        include_shap: bool = True,
    ) -> list[dict[str, Any]]:
        """Validate a batch of feature records/DataFrame and return aligned predictions."""
        X, normalized = validate_feature_batch(records)
        return self._predict_dataframe(
            X,
            normalized,
            include_interval=include_interval,
            include_shap=include_shap,
        )

    def explain_one(
        self,
        features: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Convenience entrypoint returning prediction, nominal 80% interval, and TreeSHAP."""
        return self.predict_one(
            features,
            include_interval=True,
            include_shap=True,
            metadata=metadata,
        )


def main(argv: list[str] | None = None) -> None:
    """CLI demo for single prediction with nominal 80% interval and TreeSHAP."""
    parser = argparse.ArgumentParser(
        description="Run verified production inference for a single 5-feature vector."
    )
    parser.add_argument("--lag1", type=int, required=True)
    parser.add_argument("--lag2", type=int, required=True)
    parser.add_argument("--lag7", type=int, required=True)
    parser.add_argument("--mean7", type=float, required=True)
    parser.add_argument("--weekday", type=int, required=True)
    parser.add_argument("--artifacts-dir", type=Path, default=DEFAULT_ARTIFACTS_DIR)
    parser.add_argument("--trusted-manifest", type=Path, default=DEFAULT_TRUSTED_MANIFEST_PATH)
    args = parser.parse_args(argv)

    forecaster = DemandForecaster.from_trusted_artifacts(
        artifacts_dir=args.artifacts_dir,
        trusted_manifest_path=args.trusted_manifest,
    )
    output = forecaster.explain_one(
        {
            "lag1": args.lag1,
            "lag2": args.lag2,
            "lag7": args.lag7,
            "mean7": args.mean7,
            "weekday": args.weekday,
        }
    )
    print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
