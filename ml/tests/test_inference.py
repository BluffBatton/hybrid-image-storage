"""Comprehensive security, validation, interval, and SHAP tests for LAB3-05 inference."""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
import pytest

import generate_data
import ml.persistence as persistence_mod
from ml.config import (
    CALIBRATION_FILENAME,
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_TRUSTED_MANIFEST_PATH,
    FEATURE_COLUMNS,
    MODEL_MANIFEST_FILENAME,
)
from ml.inference import (
    MAX_EXACT_FLOAT64_INT,
    DemandForecaster,
    FeatureValidationError,
    validate_feature_batch,
    validate_feature_record,
)
from ml.persistence import ModelIntegrityError, load_trusted_bundle, sha256_bytes


def _copy_trusted_sandbox(tmp_path: Path) -> tuple[Path, Path]:
    """Copy real frozen artifacts into tmp_path for isolated negative tampering tests."""
    art_copy = tmp_path / "artifacts"
    (art_copy / "models").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        DEFAULT_ARTIFACTS_DIR / "models/lightgbm_best.joblib",
        art_copy / "models/lightgbm_best.joblib",
    )
    shutil.copy2(
        DEFAULT_ARTIFACTS_DIR / MODEL_MANIFEST_FILENAME,
        art_copy / MODEL_MANIFEST_FILENAME,
    )
    shutil.copy2(
        DEFAULT_ARTIFACTS_DIR / CALIBRATION_FILENAME,
        art_copy / CALIBRATION_FILENAME,
    )
    trusted_copy = tmp_path / "trusted_artifacts.json"
    shutil.copy2(DEFAULT_TRUSTED_MANIFEST_PATH, trusted_copy)
    return art_copy, trusted_copy


def test_trusted_model_loads_cleanly_and_leaves_artifacts_immutable() -> None:
    """Real frozen model loads cleanly via trusted manifest without modifying any file."""
    tracked = [
        DEFAULT_ARTIFACTS_DIR / "models/lightgbm_best.joblib",
        DEFAULT_ARTIFACTS_DIR / MODEL_MANIFEST_FILENAME,
        DEFAULT_ARTIFACTS_DIR / CALIBRATION_FILENAME,
        DEFAULT_TRUSTED_MANIFEST_PATH,
    ]
    before = {p.name: generate_data.sha256_file(p) for p in tracked}

    forecaster = DemandForecaster.from_trusted_artifacts()
    assert forecaster.model_id == "lightgbm"
    assert forecaster.config_id == "lgbm_11"
    assert forecaster.algorithm == "LGBMRegressor"
    assert (
        forecaster.model_sha256
        == "d63a60414b0cea5ca2d82f23e13b227db1650fff9e90baefd6f2ddd6f8d07abc"
    )
    assert len(forecaster.model_version_bytes32) == 32
    assert forecaster.nominal_coverage == pytest.approx(0.80, abs=1e-12)
    assert forecaster.feature_columns == FEATURE_COLUMNS

    after = {p.name: generate_data.sha256_file(p) for p in tracked}
    assert after == before


def test_rejects_one_byte_tampered_model_before_joblib_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flipping 1 byte in the model binary must raise ModelIntegrityError BEFORE joblib.load."""
    art_copy, trusted_copy = _copy_trusted_sandbox(tmp_path)
    model_path = art_copy / "models/lightgbm_best.joblib"
    raw = bytearray(model_path.read_bytes())
    raw[-1] ^= 0x01
    model_path.write_bytes(bytes(raw))

    def forbid_joblib_load(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("joblib.load must never be invoked on a tampered model")

    monkeypatch.setattr(joblib, "load", forbid_joblib_load)

    with pytest.raises(ModelIntegrityError, match="SHA-256 mismatch"):
        load_trusted_bundle(artifacts_dir=art_copy, trusted_manifest_path=trusted_copy)


def test_rejects_tampered_model_manifest_and_calibration(tmp_path: Path) -> None:
    """Tampering model_manifest.json, calibration.json, or mismatching versions must fail."""
    # 1. Tamper model_manifest.json by 1 byte
    art1, trusted1 = _copy_trusted_sandbox(tmp_path / "case1")
    m_path = art1 / MODEL_MANIFEST_FILENAME
    m_path.write_bytes(m_path.read_bytes() + b" ")
    with pytest.raises(ModelIntegrityError, match="model_manifest"):
        load_trusted_bundle(artifacts_dir=art1, trusted_manifest_path=trusted1)

    # 2. Tamper calibration.json by 1 byte
    art2, trusted2 = _copy_trusted_sandbox(tmp_path / "case2")
    c_path = art2 / CALIBRATION_FILENAME
    c_path.write_bytes(c_path.read_bytes() + b" ")
    with pytest.raises(ModelIntegrityError, match="calibration"):
        load_trusted_bundle(artifacts_dir=art2, trusted_manifest_path=trusted2)

    # 3. Model SHA-256 mismatch inside calibration.json (even if trusted calibration hash is updated)
    art3, trusted3 = _copy_trusted_sandbox(tmp_path / "case3")
    cal_doc = json.loads((art3 / CALIBRATION_FILENAME).read_text(encoding="utf-8"))
    cal_doc["models"]["lightgbm"]["model_sha256"] = "0" * 64
    cal_bytes = (json.dumps(cal_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (art3 / CALIBRATION_FILENAME).write_bytes(cal_bytes)
    t_doc = json.loads(trusted3.read_text(encoding="utf-8"))
    t_doc["calibration_sha256"] = sha256_bytes(cal_bytes)
    trusted3.write_text(json.dumps(t_doc, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ModelIntegrityError, match="model_sha256"):
        load_trusted_bundle(artifacts_dir=art3, trusted_manifest_path=trusted3)

    # 4. Corrupted negative quantile inside calibration.json
    art4, trusted4 = _copy_trusted_sandbox(tmp_path / "case4")
    cal_doc4 = json.loads((art4 / CALIBRATION_FILENAME).read_text(encoding="utf-8"))
    cal_doc4["models"]["lightgbm"]["strata"]["S1"]["quantile"] = -0.5
    cal_bytes4 = (json.dumps(cal_doc4, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (art4 / CALIBRATION_FILENAME).write_bytes(cal_bytes4)
    t_doc4 = json.loads(trusted4.read_text(encoding="utf-8"))
    t_doc4["calibration_sha256"] = sha256_bytes(cal_bytes4)
    trusted4.write_text(json.dumps(t_doc4, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ModelIntegrityError, match="invalid quantile"):
        load_trusted_bundle(artifacts_dir=art4, trusted_manifest_path=trusted4)


@pytest.mark.parametrize(
    "bad_record,expected_match",
    [
        # Missing feature
        ({"lag1": 1, "lag2": 1, "lag7": 1, "weekday": 0}, "Missing required"),
        # Extra/unknown feature and forbidden columns
        (
            {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 0, "image_id": 42},
            "Unknown or forbidden",
        ),
        (
            {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 0, "date": "2026-10-19"},
            "Unknown or forbidden",
        ),
        (
            {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 0, "target_count": 3},
            "Unknown or forbidden",
        ),
        # Bool instead of int/float
        ({"lag1": True, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 0}, "not bool"),
        ({"lag1": 1, "lag2": 1, "lag7": 1, "mean7": False, "weekday": 0}, "not bool"),
        ({"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": True}, "not bool"),
        # Wrong types / strings / None
        ({"lag1": "5", "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 0}, "must be an integer"),
        ({"lag1": 1, "lag2": None, "lag7": 1, "mean7": 1.0, "weekday": 0}, "must be an integer"),
        # Non-integer lag floats
        ({"lag1": 1.5, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 0}, "must be an integer"),
        ({"lag1": 1, "lag2": 2.0, "lag7": 1, "mean7": 1.0, "weekday": 0}, "must be an integer"),
        # NaN / Inf / negative values
        ({"lag1": -1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 0}, "must be >= 0"),
        ({"lag1": 1, "lag2": 1, "lag7": 1, "mean7": float("nan"), "weekday": 0}, "must be finite"),
        ({"lag1": 1, "lag2": 1, "lag7": 1, "mean7": float("inf"), "weekday": 0}, "must be finite"),
        ({"lag1": 1, "lag2": 1, "lag7": 1, "mean7": -0.01, "weekday": 0}, "must be >= 0"),
        # Out-of-range weekday
        ({"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 7}, "weekday"),
        ({"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": -1}, "must be >= 0"),
    ],
)
def test_feature_validation_rejects_invalid_inputs(
    bad_record: dict[str, Any], expected_match: str
) -> None:
    """All invalid schemas, types, NaN/Inf, negatives, floats for lags, and bad weekdays fail."""
    with pytest.raises(FeatureValidationError, match=expected_match):
        validate_feature_record(bad_record)


def test_dataframe_batch_validation_and_feature_ordering() -> None:
    """Shuffled DataFrame columns are reordered to canonical FEATURE_COLUMNS; bad DF rejected."""
    df_shuffled = pd.DataFrame(
        {
            "weekday": [5, 0],
            "mean7": [10.5, 0.0],
            "lag7": [12, 0],
            "lag2": [8, 0],
            "lag1": [15, 0],
        }
    )
    X, norm = validate_feature_batch(df_shuffled)
    assert list(X.columns) == list(FEATURE_COLUMNS)
    assert norm[0]["lag1"] == 15
    assert norm[0]["weekday"] == 5

    # DataFrame with extra forbidden column fails
    df_extra = df_shuffled.copy()
    df_extra["image_id"] = [1, 2]
    with pytest.raises(FeatureValidationError, match="Unknown or forbidden"):
        validate_feature_batch(df_extra)

    # Empty batch fails
    with pytest.raises(FeatureValidationError, match="must not be empty"):
        validate_feature_batch([])


def test_single_vs_batch_consistency_intervals_shap_and_no_reloading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single and batch agree; intervals match frozen calibration; SHAP is additive; no reload."""
    forecaster = DemandForecaster.from_trusted_artifacts()

    # Prove model is NEVER reloaded on predict calls!
    def forbid_reload(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Model must be loaded once per DemandForecaster instance")

    monkeypatch.setattr(joblib, "load", forbid_reload)
    monkeypatch.setattr(persistence_mod, "load_verified_model", forbid_reload)

    # Include cold-start zero, medium demand, hot demand, and a very high Zipf peak (no artificial cap).
    records = [
        {"lag1": 0, "lag2": 0, "lag7": 0, "mean7": 0.0, "weekday": 0},
        {"lag1": 2, "lag2": 1, "lag7": 3, "mean7": 2.142857143, "weekday": 3},
        {"lag1": 25, "lag2": 18, "lag7": 30, "mean7": 22.5, "weekday": 5},
        {"lag1": 1500, "lag2": 1200, "lag7": 1400, "mean7": 1350.0, "weekday": 5},
    ]

    # Also test shuffled key ordering in single dict matches canonical batch
    shuffled_first = {
        "weekday": 5,
        "mean7": 22.5,
        "lag7": 30,
        "lag2": 18,
        "lag1": 25,
    }

    batch_out = forecaster.predict_batch(records, include_interval=True, include_shap=True)
    assert len(batch_out) == len(records)

    cal_doc = json.loads((DEFAULT_ARTIFACTS_DIR / CALIBRATION_FILENAME).read_text(encoding="utf-8"))
    expected_q = {
        s: float(cal_doc["models"]["lightgbm"]["strata"][s]["quantile"])
        for s in ("S0", "S1", "S2")
    }

    for rec, b_item in zip(records, batch_out):
        s_item = forecaster.predict_one(rec, include_interval=True, include_shap=True)
        assert s_item["raw_prediction"] == pytest.approx(b_item["raw_prediction"], abs=1e-12)
        assert s_item["prediction"] == pytest.approx(b_item["prediction"], abs=1e-12)
        assert s_item["lower"] == pytest.approx(b_item["lower"], abs=1e-12)
        assert s_item["upper"] == pytest.approx(b_item["upper"], abs=1e-12)
        assert s_item["stratum"] == b_item["stratum"]
        assert s_item["shap_base_value"] == pytest.approx(b_item["shap_base_value"], abs=1e-12)

        # Verify frozen interval bounds
        q = expected_q[s_item["stratum"]]
        assert s_item["lower"] == pytest.approx(max(0.0, s_item["prediction"] - q), abs=1e-12)
        assert s_item["upper"] == pytest.approx(s_item["prediction"] + q, abs=1e-12)

        # Verify individual SHAP additivity against raw_prediction BEFORE clipping
        contribs = s_item["shap_contributions"]
        assert [c["feature"] for c in contribs] == list(FEATURE_COLUMNS)
        reconstructed = s_item["shap_base_value"] + sum(c["shap_value"] for c in contribs)
        assert abs(reconstructed - s_item["raw_prediction"]) < 1e-5
        for c in contribs:
            assert c["abs_shap_value"] == pytest.approx(abs(c["shap_value"]), abs=1e-12)
            assert c["direction"] in ("positive", "negative", "neutral")

    shuffled_out = forecaster.explain_one(shuffled_first, metadata={"mode": "synthetic_demo"})
    assert shuffled_out["prediction"] == pytest.approx(batch_out[2]["prediction"], abs=1e-12)
    assert shuffled_out["metadata"] == {"mode": "synthetic_demo"}


def test_negative_raw_prediction_preserves_shap_additivity_and_clips_output() -> None:
    """Negative raw_prediction must clip prediction to 0 without altering raw SHAP contributions."""

    class _NegativeRawStub:
        def predict(self, X: pd.DataFrame, pred_contrib: bool = False) -> np.ndarray:
            n = len(X)
            if pred_contrib:
                # 5 feature contributions + base_value summing exactly to -0.25
                row = np.array([-0.50, -0.10, -0.30, -0.20, 0.05, 0.80], dtype=np.float64)
                return np.tile(row, (n, 1))
            return np.full(n, -0.25, dtype=np.float64)

    bundle = {
        "model": _NegativeRawStub(),
        "model_id": "lightgbm",
        "config_id": "lgbm_11",
        "algorithm": "LGBMRegressor",
        "model_sha256": "a" * 64,
        "model_manifest_sha256": "b" * 64,
        "calibration_sha256": "c" * 64,
        "val_cal_sha256": "d" * 64,
        "nominal_coverage": 0.80,
        "model_calibration": {
            "strata": {
                "S0": {"quantile": 1.0},
                "S1": {"quantile": 2.0},
                "S2": {"quantile": 5.0},
            }
        },
    }
    forecaster = DemandForecaster(bundle)
    out = forecaster.explain_one({"lag1": 0, "lag2": 0, "lag7": 0, "mean7": 0.0, "weekday": 0})

    assert out["raw_prediction"] == pytest.approx(-0.25, abs=1e-12)
    assert out["prediction"] == 0.0
    assert out["clipped_to_zero"] is True
    assert out["stratum"] == "S0"
    assert out["lower"] == 0.0
    assert out["upper"] == pytest.approx(1.0, abs=1e-12)

    # SHAP explains raw_prediction (-0.25), NOT post-clipped 0.0!
    reconstructed = out["shap_base_value"] + sum(
        c["shap_value"] for c in out["shap_contributions"]
    )
    assert math.isclose(reconstructed, -0.25, abs_tol=1e-12)
    assert out["shap_additivity_error"] < 1e-12


def test_regression_object_dtype_dataframe_valid_and_invalid_weekday() -> None:
    """Object-dtype DataFrames must match the exact single-record validation contract."""
    forecaster = DemandForecaster.from_trusted_artifacts()

    # Valid object-dtype DataFrame must be accepted and match standard numeric DataFrame.
    df_obj_valid = pd.DataFrame(
        {
            "lag1": pd.Series([5, 0], dtype=object),
            "lag2": pd.Series([4, 0], dtype=object),
            "lag7": pd.Series([6, 0], dtype=object),
            "mean7": pd.Series([4.5, 0], dtype=object),
            "weekday": pd.Series([6, 0], dtype=object),
        }
    )
    df_num_valid = pd.DataFrame(
        {
            "lag1": [5, 0],
            "lag2": [4, 0],
            "lag7": [6, 0],
            "mean7": [4.5, 0.0],
            "weekday": [6, 0],
        }
    )
    out_obj = forecaster.predict_batch(df_obj_valid, include_interval=True, include_shap=True)
    out_num = forecaster.predict_batch(df_num_valid, include_interval=True, include_shap=True)
    assert out_obj[0]["prediction"] == pytest.approx(out_num[0]["prediction"], abs=1e-12)
    assert out_obj[1]["prediction"] == pytest.approx(out_num[1]["prediction"], abs=1e-12)

    # Object-dtype DataFrame with weekday=7 must be rejected!
    df_obj_bad_wd = df_obj_valid.copy()
    df_obj_bad_wd.loc[0, "weekday"] = 7
    with pytest.raises(FeatureValidationError, match="weekday"):
        validate_feature_batch(df_obj_bad_wd)


def test_regression_rejects_complex_and_precision_losing_large_integers() -> None:
    """Complex numbers and integers exceeding exact float64 precision (2**53) must fail."""
    # Complex mean7 in single dict, complex-dtype DF, and object-dtype DF
    with pytest.raises(FeatureValidationError, match="complex"):
        validate_feature_record(
            {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1 + 2j, "weekday": 0}
        )

    df_complex = pd.DataFrame(
        {"lag1": [1], "lag2": [1], "lag7": [1], "mean7": [1 + 2j], "weekday": [0]}
    )
    with pytest.raises(FeatureValidationError, match="complex"):
        validate_feature_batch(df_complex)

    df_obj_complex = pd.DataFrame(
        {
            "lag1": pd.Series([1], dtype=object),
            "lag2": pd.Series([1], dtype=object),
            "lag7": pd.Series([1], dtype=object),
            "mean7": pd.Series([1 + 2j], dtype=object),
            "weekday": pd.Series([0], dtype=object),
        }
    )
    with pytest.raises(FeatureValidationError, match="complex"):
        validate_feature_batch(df_obj_complex)

    # Large integers above 2**53 lose precision in float64 -> rejected everywhere
    too_large = MAX_EXACT_FLOAT64_INT + 1
    with pytest.raises(FeatureValidationError, match="float64"):
        validate_feature_record(
            {"lag1": too_large, "lag2": 0, "lag7": 0, "mean7": 0.0, "weekday": 0}
        )

    df_large_int64 = pd.DataFrame(
        {"lag1": [too_large], "lag2": [0], "lag7": [0], "mean7": [0.0], "weekday": [0]}
    )
    with pytest.raises(FeatureValidationError, match="float64"):
        validate_feature_batch(df_large_int64)

    df_large_obj = pd.DataFrame(
        {
            "lag1": pd.Series([10**30], dtype=object),
            "lag2": pd.Series([0], dtype=object),
            "lag7": pd.Series([0], dtype=object),
            "mean7": pd.Series([0.0], dtype=object),
            "weekday": pd.Series([0], dtype=object),
        }
    )
    with pytest.raises(FeatureValidationError, match="float64"):
        validate_feature_batch(df_large_obj)

    # Exact 2**53 boundary and realistic high peaks remain valid (no arbitrary popularity cap)
    ok_rec = validate_feature_record(
        {"lag1": MAX_EXACT_FLOAT64_INT, "lag2": 10_000_000, "lag7": 0, "mean7": 1e9, "weekday": 0}
    )
    assert ok_rec["lag1"] == MAX_EXACT_FLOAT64_INT


def test_regression_non_finite_inference_outputs_rejected() -> None:
    """NaN/Inf in raw predictions, interval bounds, or SHAP values must raise RuntimeError."""
    base_bundle: dict[str, Any] = {
        "model_id": "lightgbm",
        "config_id": "lgbm_11",
        "algorithm": "LGBMRegressor",
        "model_sha256": "a" * 64,
        "model_manifest_sha256": "b" * 64,
        "calibration_sha256": "c" * 64,
        "val_cal_sha256": "d" * 64,
        "nominal_coverage": 0.80,
        "model_calibration": {
            "strata": {
                "S0": {"quantile": 1.0},
                "S1": {"quantile": 2.0},
                "S2": {"quantile": 5.0},
            }
        },
    }
    sample = {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 0}

    # 1. NaN raw prediction
    class _NanPredStub:
        def predict(self, X: pd.DataFrame, pred_contrib: bool = False) -> np.ndarray:
            return np.full(len(X), np.nan)

    with pytest.raises(RuntimeError, match="NaN or Inf"):
        DemandForecaster({**base_bundle, "model": _NanPredStub()}).predict_one(
            sample, include_interval=False, include_shap=False
        )

    # 2. Infinite upper interval bound (overflow on huge prediction + radius)
    class _HugePredStub:
        def predict(self, X: pd.DataFrame, pred_contrib: bool = False) -> np.ndarray:
            return np.full(len(X), 1e308)

    huge_cal_bundle = {
        **base_bundle,
        "model": _HugePredStub(),
        "model_calibration": {
            "strata": {
                "S0": {"quantile": 1.0},
                "S1": {"quantile": 2.0},
                "S2": {"quantile": 1e308},
            }
        },
    }
    with pytest.raises(RuntimeError, match="interval bounds"):
        DemandForecaster(huge_cal_bundle).predict_one(
            sample, include_interval=True, include_shap=False
        )

    # 3. NaN inside SHAP contribution (must NOT slip past max_err >= tol!)
    class _NanShapStub:
        def predict(self, X: pd.DataFrame, pred_contrib: bool = False) -> np.ndarray:
            if pred_contrib:
                return np.array([[np.nan, 0.0, 0.0, 0.0, 0.0, 1.0]])
            return np.array([1.0])

    with pytest.raises(RuntimeError, match="NaN or Inf SHAP"):
        DemandForecaster({**base_bundle, "model": _NanShapStub()}).predict_one(
            sample, include_interval=False, include_shap=True
        )

    # 4. Inf in SHAP base_value
    class _InfBaseShapStub:
        def predict(self, X: pd.DataFrame, pred_contrib: bool = False) -> np.ndarray:
            if pred_contrib:
                return np.array([[0.0, 0.0, 0.0, 0.0, 0.0, np.inf]])
            return np.array([1.0])

    with pytest.raises(RuntimeError, match="NaN or Inf SHAP"):
        DemandForecaster({**base_bundle, "model": _InfBaseShapStub()}).predict_one(
            sample, include_interval=False, include_shap=True
        )


def test_regression_unsupported_schema_version_and_path_traversal_rejected(
    tmp_path: Path,
) -> None:
    """Unsupported schema_version and paths escaping artifacts_dir must raise ModelIntegrityError."""
    # 1. Unsupported schema_version in trusted_artifacts.json
    art1, trusted1 = _copy_trusted_sandbox(tmp_path / "schema_trusted")
    t1 = json.loads(trusted1.read_text(encoding="utf-8"))
    t1["schema_version"] = "2.0"
    trusted1.write_text(json.dumps(t1, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ModelIntegrityError, match="schema_version"):
        load_trusted_bundle(artifacts_dir=art1, trusted_manifest_path=trusted1)

    # 2. Path traversal outside artifacts_dir in model_artifact_path
    art2, trusted2 = _copy_trusted_sandbox(tmp_path / "traversal")
    outside_model = tmp_path / "outside.joblib"
    shutil.copy2(art2 / "models/lightgbm_best.joblib", outside_model)

    m2_path = art2 / MODEL_MANIFEST_FILENAME
    m2 = json.loads(m2_path.read_text(encoding="utf-8"))
    m2["models"]["lightgbm"]["artifact_path"] = "../outside.joblib"
    m2_bytes = (json.dumps(m2, indent=2, sort_keys=True) + "\n").encode("utf-8")
    m2_path.write_bytes(m2_bytes)

    t2 = json.loads(trusted2.read_text(encoding="utf-8"))
    t2["model_artifact_path"] = "../outside.joblib"
    t2["model_manifest_sha256"] = sha256_bytes(m2_bytes)
    trusted2.write_text(json.dumps(t2, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(ModelIntegrityError, match="Path traversal"):
        load_trusted_bundle(artifacts_dir=art2, trusted_manifest_path=trusted2)

    # 3. Absolute path in model_artifact_path
    t2["model_artifact_path"] = str(outside_model.resolve())
    m2["models"]["lightgbm"]["artifact_path"] = t2["model_artifact_path"]
    m2_bytes_abs = (json.dumps(m2, indent=2, sort_keys=True) + "\n").encode("utf-8")
    m2_path.write_bytes(m2_bytes_abs)
    t2["model_manifest_sha256"] = sha256_bytes(m2_bytes_abs)
    trusted2.write_text(json.dumps(t2, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(ModelIntegrityError, match="Absolute path forbidden"):
        load_trusted_bundle(artifacts_dir=art2, trusted_manifest_path=trusted2)
