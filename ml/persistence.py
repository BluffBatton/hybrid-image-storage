"""Secure, TOCTOU-free model & calibration artifact verification and loading (LAB3-05).

Security design (KISS, no PKI or external artifact server):
- A trusted deployment manifest (``ml/trusted_artifacts.json``, designed to be
  versioned in Git and supplied from a trusted repository revision) serves as the
  root of trust pinning the approved SHA-256 digests of the model binary, immutable
  ``model_manifest.json``, frozen ``calibration.json``, and recorded ``val_cal.csv``
  provenance digest.
- Every artifact file is read ONCE into memory, its SHA-256 is verified via
  ``hmac.compare_digest``, and JSON parsing or ``joblib.load(io.BytesIO(raw_bytes))``
  operates strictly on those verified in-memory bytes — eliminating disk TOCTOU swaps
  between hash verification and deserialization.
- Does NOT require prior on-chain registration in ``CacheAuditRegistry`` (avoiding
  circular dependency before first ``publishAudit``).
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import math
from pathlib import Path
from typing import Any

import joblib

from ml.calibration import STRATUM_ORDER
from ml.config import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_TRUSTED_MANIFEST_PATH,
    FEATURE_COLUMNS,
)


SUPPORTED_SCHEMA_VERSION = "1.0"


class ModelIntegrityError(ValueError):
    """Raised when a model, manifest, or calibration artifact fails integrity or schema checks."""


def _is_valid_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


def write_artifact_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def sha256_bytes(data: bytes) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of an in-memory byte buffer."""
    return hashlib.sha256(data).hexdigest()


def _read_verified_bytes(path: Path, expected_sha256: str, *, label: str) -> bytes:
    """Read a local file once into memory and verify its SHA-256 before returning bytes."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Required {label} not found: {path}")
    if not _is_valid_sha256_hex(expected_sha256):
        raise ModelIntegrityError(f"Invalid expected SHA-256 digest for {label}: {expected_sha256!r}")

    raw_bytes = path.read_bytes()
    actual_sha = sha256_bytes(raw_bytes)
    if not hmac.compare_digest(actual_sha.lower(), expected_sha256.lower()):
        raise ModelIntegrityError(
            f"SHA-256 mismatch for {label} '{path.name}': "
            f"expected {expected_sha256.lower()}, got {actual_sha.lower()}"
        )
    return raw_bytes


def load_verified_model(artifact_path: Path, expected_sha256: str) -> Any:
    """Verify SHA-256 on in-memory bytes and deserialize via ``joblib.load(BytesIO)``.

    Eliminates TOCTOU file replacement between hash verification and deserialization
    and never invokes ``joblib.load`` if integrity verification fails.
    """
    raw_bytes = _read_verified_bytes(
        Path(artifact_path),
        expected_sha256,
        label="model artifact",
    )
    return joblib.load(io.BytesIO(raw_bytes))


def _resolve_contained_path(base_dir: Path, relative_path: str, *, label: str) -> Path:
    """Resolve a relative artifact path and ensure it stays strictly inside ``base_dir``."""
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise ModelIntegrityError(f"Invalid relative path for {label}: {relative_path!r}")
    rel = Path(relative_path)
    if rel.is_absolute():
        raise ModelIntegrityError(f"Absolute path forbidden for {label}: {relative_path!r}")
    base_resolved = base_dir.resolve()
    target_resolved = (base_resolved / rel).resolve()
    if not target_resolved.is_relative_to(base_resolved):
        raise ModelIntegrityError(f"Path traversal detected for {label}: {relative_path!r}")
    return target_resolved


def _validate_trusted_manifest(trusted: dict[str, Any]) -> None:
    required_keys = (
        "schema_version",
        "model_id",
        "config_id",
        "algorithm",
        "model_artifact_path",
        "model_sha256",
        "model_manifest_file",
        "model_manifest_sha256",
        "calibration_file",
        "calibration_sha256",
        "val_cal_sha256",
        "feature_columns",
        "nominal_coverage",
    )
    missing = [k for k in required_keys if k not in trusted]
    if missing:
        raise ModelIntegrityError(f"Trusted manifest missing required keys: {missing}")

    if trusted["schema_version"] != SUPPORTED_SCHEMA_VERSION:
        raise ModelIntegrityError(
            f"Unsupported trusted manifest schema_version={trusted['schema_version']!r} "
            f"(expected {SUPPORTED_SCHEMA_VERSION!r})"
        )

    for sha_key in (
        "model_sha256",
        "model_manifest_sha256",
        "calibration_sha256",
        "val_cal_sha256",
    ):
        if not _is_valid_sha256_hex(trusted[sha_key]):
            raise ModelIntegrityError(f"Trusted manifest has invalid {sha_key}: {trusted[sha_key]!r}")

    if list(trusted["feature_columns"]) != list(FEATURE_COLUMNS):
        raise ModelIntegrityError(
            f"Trusted manifest feature_columns mismatch: {trusted['feature_columns']!r} "
            f"(expected {list(FEATURE_COLUMNS)!r})"
        )

    cov = trusted["nominal_coverage"]
    if isinstance(cov, bool) or not isinstance(cov, (int, float)) or not math.isfinite(cov) or not (0.0 < cov <= 1.0):
        raise ModelIntegrityError(f"Trusted manifest has invalid nominal_coverage: {cov!r}")


def _validate_model_manifest(
    model_manifest: dict[str, Any],
    trusted: dict[str, Any],
) -> dict[str, Any]:
    if model_manifest.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        raise ModelIntegrityError(
            f"Unsupported model_manifest.json schema_version={model_manifest.get('schema_version')!r} "
            f"(expected {SUPPORTED_SCHEMA_VERSION!r})"
        )
    if list(model_manifest.get("feature_columns", [])) != list(FEATURE_COLUMNS):
        raise ModelIntegrityError(
            f"model_manifest.json feature_columns mismatch: {model_manifest.get('feature_columns')!r}"
        )
    model_id = trusted["model_id"]
    if model_manifest.get("selected_model_id") != model_id:
        raise ModelIntegrityError(
            f"model_manifest.json selected_model_id={model_manifest.get('selected_model_id')!r} "
            f"does not match trusted model_id={model_id!r}"
        )
    models = model_manifest.get("models")
    if not isinstance(models, dict) or model_id not in models:
        raise ModelIntegrityError(f"model_manifest.json missing model entry for '{model_id}'")

    entry = models[model_id]
    if entry.get("artifact_path") != trusted["model_artifact_path"]:
        raise ModelIntegrityError(
            f"model_manifest.json artifact_path={entry.get('artifact_path')!r} "
            f"!= trusted {trusted['model_artifact_path']!r}"
        )
    if not hmac.compare_digest(str(entry.get("sha256", "")).lower(), trusted["model_sha256"].lower()):
        raise ModelIntegrityError("model_manifest.json model sha256 does not match trusted digest")
    if entry.get("config_id") != trusted["config_id"]:
        raise ModelIntegrityError(
            f"model_manifest.json config_id={entry.get('config_id')!r} != trusted {trusted['config_id']!r}"
        )
    return entry


def _validate_calibration(
    calibration: dict[str, Any],
    trusted: dict[str, Any],
) -> dict[str, Any]:
    if calibration.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        raise ModelIntegrityError(
            f"Unsupported calibration.json schema_version={calibration.get('schema_version')!r} "
            f"(expected {SUPPORTED_SCHEMA_VERSION!r})"
        )
    model_id = trusted["model_id"]
    if not hmac.compare_digest(
        str(calibration.get("val_cal_sha256", "")).lower(),
        trusted["val_cal_sha256"].lower(),
    ):
        raise ModelIntegrityError("calibration.json val_cal_sha256 does not match trusted digest")

    models = calibration.get("models")
    if not isinstance(models, dict) or model_id not in models:
        raise ModelIntegrityError(f"calibration.json missing calibration entry for '{model_id}'")

    model_cal = models[model_id]
    if not hmac.compare_digest(
        str(model_cal.get("model_sha256", "")).lower(),
        trusted["model_sha256"].lower(),
    ):
        raise ModelIntegrityError(
            f"calibration.json model_sha256 for '{model_id}' does not match trusted model digest"
        )
    if not hmac.compare_digest(
        str(model_cal.get("val_cal_sha256", "")).lower(),
        trusted["val_cal_sha256"].lower(),
    ):
        raise ModelIntegrityError(
            f"calibration.json per-model val_cal_sha256 for '{model_id}' does not match trusted digest"
        )

    cov = model_cal.get("nominal_coverage")
    if isinstance(cov, bool) or not isinstance(cov, (int, float)) or not math.isfinite(cov) or not (0.0 < cov <= 1.0):
        raise ModelIntegrityError(f"calibration.json has invalid nominal_coverage: {cov!r}")
    if abs(float(cov) - float(trusted["nominal_coverage"])) > 1e-12:
        raise ModelIntegrityError(
            f"calibration.json nominal_coverage={cov} != trusted {trusted['nominal_coverage']}"
        )

    strata = model_cal.get("strata")
    if not isinstance(strata, dict):
        raise ModelIntegrityError(f"calibration.json missing strata mapping for '{model_id}'")

    for stratum_name in STRATUM_ORDER:
        if stratum_name not in strata or not isinstance(strata[stratum_name], dict):
            raise ModelIntegrityError(f"calibration.json missing stratum '{stratum_name}'")
        q = strata[stratum_name].get("quantile")
        if isinstance(q, bool) or not isinstance(q, (int, float)) or not math.isfinite(q) or q < 0.0:
            raise ModelIntegrityError(
                f"calibration.json has invalid quantile in stratum '{stratum_name}': {q!r}"
            )

    return model_cal


def load_trusted_bundle(
    *,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    trusted_manifest_path: Path = DEFAULT_TRUSTED_MANIFEST_PATH,
) -> dict[str, Any]:
    """Verify and load the approved production model, immutable manifest, and calibration bundle."""
    artifacts_dir = Path(artifacts_dir)
    trusted_manifest_path = Path(trusted_manifest_path)

    if not trusted_manifest_path.is_file():
        raise FileNotFoundError(f"Trusted deployment manifest not found: {trusted_manifest_path}")
    try:
        trusted = json.loads(trusted_manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ModelIntegrityError(f"Malformed JSON in trusted manifest: {exc}") from exc
    if not isinstance(trusted, dict):
        raise ModelIntegrityError("Trusted manifest root must be a JSON object")
    _validate_trusted_manifest(trusted)

    manifest_path = _resolve_contained_path(
        artifacts_dir, trusted["model_manifest_file"], label="model_manifest"
    )
    manifest_raw = _read_verified_bytes(
        manifest_path, trusted["model_manifest_sha256"], label="model_manifest"
    )
    try:
        model_manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelIntegrityError(f"Malformed JSON in verified model_manifest: {exc}") from exc
    model_entry = _validate_model_manifest(model_manifest, trusted)

    calibration_path = _resolve_contained_path(
        artifacts_dir, trusted["calibration_file"], label="calibration"
    )
    calibration_raw = _read_verified_bytes(
        calibration_path, trusted["calibration_sha256"], label="calibration"
    )
    try:
        calibration_doc = json.loads(calibration_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelIntegrityError(f"Malformed JSON in verified calibration: {exc}") from exc
    model_calibration = _validate_calibration(calibration_doc, trusted)

    model_path = _resolve_contained_path(
        artifacts_dir, trusted["model_artifact_path"], label="model artifact"
    )
    model_obj = load_verified_model(model_path, trusted["model_sha256"])

    return {
        "model": model_obj,
        "model_id": trusted["model_id"],
        "config_id": trusted["config_id"],
        "algorithm": model_entry.get("algorithm", trusted["algorithm"]),
        "model_sha256": trusted["model_sha256"].lower(),
        "model_manifest_sha256": trusted["model_manifest_sha256"].lower(),
        "calibration_sha256": trusted["calibration_sha256"].lower(),
        "val_cal_sha256": trusted["val_cal_sha256"].lower(),
        "nominal_coverage": float(model_calibration["nominal_coverage"]),
        "feature_columns": FEATURE_COLUMNS,
        "model_entry": model_entry,
        "model_calibration": model_calibration,
    }
