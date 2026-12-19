"""Canonical input/report JSON builders, SHA-256 verification, and AuditInput helpers.

Schema version 2.0 is used by the real ML Oracle Service (Lab 3) to remain cleanly
distinguishable from Lab 2's mock_oracle.py (schemaVersion 1.0, mock-v1.0).
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from backend.crypto_storage import verify_sha256
from backend.db.queries import (
    UINT64_MAX,
    normalize_eth_address,
    normalize_sha256_hex,
    normalize_uint256,
)
from ml.config import FEATURE_COLUMNS, REPO_ROOT
from ml.inference import SHAP_ADDITIVITY_TOL

ORACLE_REPORT_SCHEMA_VERSION = "2.0"
PREDICTION_SCALE = 100
UINT32_MAX = (1 << 32) - 1
MAX_REPORT_URI_LENGTH = 256
ALLOWED_DECISION_SOURCES = frozenset({"cache_planner", "operator_demo"})
ALLOWED_MODES = frozenset({"live_runtime", "synthetic_demo"})

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class OracleReportError(ValueError):
    """Raised when oracle input/report payloads, hashes, paths, or AuditInput are invalid."""


def validate_safe_deployment_id(deployment_id: str) -> str:
    """Validate deployment_id as a path-safe single directory segment (no traversal)."""
    if not isinstance(deployment_id, str):
        raise OracleReportError("deployment_id must be a string")
    cleaned = deployment_id.strip()
    if cleaned in {".", ".."} or not _SAFE_SEGMENT_RE.match(cleaned):
        raise OracleReportError(
            f"Unsafe deployment_id '{deployment_id}': expected 1..64 chars matching [A-Za-z0-9._-]"
        )
    return cleaned


def model_sha256_to_bytes32(model_sha256: str) -> bytes:
    """Convert canonical 64-hex SHA-256 of the model file into exact raw 32 bytes (bytes32)."""
    digest_hex = normalize_sha256_hex(model_sha256, "model_sha256")
    raw = bytes.fromhex(digest_hex)
    if len(raw) != 32 or raw == b"\x00" * 32:
        raise OracleReportError("model_sha256 must decode to 32 non-zero bytes")
    return raw


def scale_prediction_to_uint32(predicted_count: float | Decimal | int | str) -> int:
    """Scale non-negative demand forecast by PREDICTION_SCALE=100 into Solidity uint32.

    Matches CacheAuditRegistry.PREDICTION_SCALE and Lab 2 rounding (ROUND_HALF_UP via Decimal).
    """
    if isinstance(predicted_count, bool):
        raise OracleReportError("predicted_count must not be bool")
    if isinstance(predicted_count, float) and not math.isfinite(predicted_count):
        raise OracleReportError("predicted_count must be finite")
    try:
        dec = Decimal(str(predicted_count))
    except InvalidOperation as exc:
        raise OracleReportError(f"Invalid predicted_count value: {predicted_count!r}") from exc
    if not dec.is_finite() or dec < 0:
        raise OracleReportError(f"predicted_count must be finite and >= 0, got {predicted_count!r}")
    scaled = int((dec * PREDICTION_SCALE).to_integral_value(rounding=ROUND_HALF_UP))
    if scaled < 0 or scaled > UINT32_MAX:
        raise OracleReportError(f"predictedRequestsScaled {scaled} exceeds uint32 range [0, {UINT32_MAX}]")
    return scaled


def date_to_utc_period_bounds(forecast_date: date) -> tuple[datetime, datetime, int, int]:
    """Return (period_start_dt, period_end_dt, period_start_ts, period_end_ts) for UTC day d."""
    if isinstance(forecast_date, datetime) or not isinstance(forecast_date, date):
        raise OracleReportError("forecast_date must be a datetime.date")
    start_dt = datetime(forecast_date.year, forecast_date.month, forecast_date.day, tzinfo=timezone.utc)
    end_dt = start_dt + timedelta(days=1)
    start_ts = int(start_dt.timestamp())
    end_ts = int(end_dt.timestamp())
    if not (0 < start_ts < end_ts <= UINT64_MAX):
        raise OracleReportError("Forecast UTC period timestamps exceed uint64 bounds")
    return start_dt, end_dt, start_ts, end_ts


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize payload deterministically to UTF-8 JSON with LF newlines, rejecting NaN/Inf."""
    try:
        rendered = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise OracleReportError(f"Failed to serialize canonical JSON without NaN/Inf: {exc}") from exc
    return (rendered + "\n").encode("utf-8")


def build_input_payload(
    *,
    chain_id: int,
    deployment_id: str,
    image_registry_address: str,
    audit_registry_address: str,
    onchain_image_id: int,
    mode: str,
    feature_source: str,
    forecast_date: date,
    features: Mapping[str, Any],
    dataset_image_id: int | None = None,
    history_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build canonical input snapshot payload (contains zero secrets or local paths)."""
    cid = normalize_uint256(chain_id, "chain_id")
    dep = validate_safe_deployment_id(deployment_id)
    img_reg = normalize_eth_address(image_registry_address, "image_registry_address")
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    img_id = normalize_uint256(onchain_image_id, "onchain_image_id")
    if mode not in ALLOWED_MODES:
        raise OracleReportError(f"Unsupported mode '{mode}'")
    if mode == "synthetic_demo":
        if dataset_image_id is None or isinstance(dataset_image_id, bool) or not (1 <= int(dataset_image_id) <= 1000):
            raise OracleReportError("synthetic_demo requires dataset_image_id in [1, 1000]")
    elif dataset_image_id is not None:
        raise OracleReportError("live_runtime must not set dataset_image_id")

    _, _, period_start_ts, period_end_ts = date_to_utc_period_bounds(forecast_date)

    if set(features.keys()) != set(FEATURE_COLUMNS):
        raise OracleReportError(f"features must contain exact keys {FEATURE_COLUMNS}")

    payload: dict[str, Any] = {
        "schemaVersion": ORACLE_REPORT_SCHEMA_VERSION,
        "chainId": cid,
        "deploymentId": dep,
        "contracts": {
            "imageRegistry": img_reg,
            "cacheAuditRegistry": audit_reg,
        },
        "onchainImageId": img_id,
        "mode": mode,
        "featureSource": feature_source,
        "datasetImageId": int(dataset_image_id) if dataset_image_id is not None else None,
        "forecastDate": forecast_date.isoformat(),
        "periodStart": period_start_ts,
        "periodEnd": period_end_ts,
        "features": {
            "lag1": int(features["lag1"]),
            "lag2": int(features["lag2"]),
            "lag7": int(features["lag7"]),
            "mean7": float(features["mean7"]),
            "weekday": int(features["weekday"]),
        },
    }
    if history_metadata is not None:
        payload["historyMetadata"] = dict(history_metadata)
    return payload


def build_report_payload(
    *,
    input_payload: Mapping[str, Any],
    input_data_hash_hex: str,
    model_id: str,
    config_id: str,
    algorithm: str,
    model_sha256: str,
    prediction_result: Mapping[str, Any],
    should_cache: bool,
    decision_source: str,
) -> dict[str, Any]:
    """Build canonical off-chain audit report payload (excludes reportHash, secrets, and local paths)."""
    if not isinstance(should_cache, bool):
        raise OracleReportError(
            "should_cache must be an explicit bool (never silently coerce None to False)"
        )
    if decision_source not in ALLOWED_DECISION_SOURCES:
        raise OracleReportError(
            f"decision_source must be one of {sorted(ALLOWED_DECISION_SOURCES)}, got {decision_source!r}"
        )

    m_hash = normalize_sha256_hex(model_sha256, "model_sha256")
    in_hash = normalize_sha256_hex(input_data_hash_hex, "input_data_hash_hex")

    raw_pred = float(prediction_result["raw_prediction"])
    pred_count = float(prediction_result["prediction"])
    low = float(prediction_result["lower"])
    high = float(prediction_result["upper"])
    nom_cov = float(prediction_result["nominal_coverage"])
    stratum = str(prediction_result["stratum"])
    clipped = bool(prediction_result["clipped_to_zero"])
    base_val = float(prediction_result["shap_base_value"])
    add_err = float(prediction_result["shap_additivity_error"])
    contributions = prediction_result["shap_contributions"]

    for name, val in (
        ("raw_prediction", raw_pred),
        ("prediction", pred_count),
        ("lower", low),
        ("upper", high),
        ("nominal_coverage", nom_cov),
        ("shap_base_value", base_val),
        ("shap_additivity_error", add_err),
    ):
        if not math.isfinite(val):
            raise OracleReportError(f"Non-finite value for {name}: {val!r}")
    if add_err >= SHAP_ADDITIVITY_TOL:
        raise OracleReportError(f"SHAP additivity error {add_err:.3e} exceeds tolerance")
    if not isinstance(contributions, Sequence) or len(contributions) != len(FEATURE_COLUMNS):
        raise OracleReportError("shap_contributions must contain 5 feature entries")

    scaled = scale_prediction_to_uint32(pred_count)

    return {
        "schemaVersion": ORACLE_REPORT_SCHEMA_VERSION,
        "chainId": int(input_payload["chainId"]),
        "deploymentId": str(input_payload["deploymentId"]),
        "contracts": dict(input_payload["contracts"]),
        "onchainImageId": int(input_payload["onchainImageId"]),
        "mode": str(input_payload["mode"]),
        "featureSource": str(input_payload["featureSource"]),
        "datasetImageId": input_payload["datasetImageId"],
        "forecastDate": str(input_payload["forecastDate"]),
        "periodStart": int(input_payload["periodStart"]),
        "periodEnd": int(input_payload["periodEnd"]),
        "features": dict(input_payload["features"]),
        "model": {
            "modelId": str(model_id),
            "configId": str(config_id),
            "algorithm": str(algorithm),
            "modelSha256": m_hash,
        },
        "inputDataHash": "0x" + in_hash,
        "prediction": {
            "rawPrediction": raw_pred,
            "predictedCount": pred_count,
            "predictionScale": PREDICTION_SCALE,
            "predictedRequestsScaled": scaled,
            "clippedToZero": clipped,
            "interval": {
                "low": low,
                "high": high,
                "nominalCoverage": nom_cov,
                "stratum": stratum,
            },
        },
        "shap": {
            "baseValue": base_val,
            "additivityError": add_err,
            "contributions": [dict(c) for c in contributions],
        },
        "cachingDecision": {
            "shouldCache": should_cache,
            "decisionSource": decision_source,
        },
    }


def _safe_scoped_artifact_path(
    base_dir: Path,
    *,
    chain_id: int,
    deployment_id: str,
    filename: str,
) -> Path:
    cid = normalize_uint256(chain_id, "chain_id")
    dep = validate_safe_deployment_id(deployment_id)
    if "/" in filename or "\\" in filename or ".." in filename or not _SAFE_SEGMENT_RE.match(filename):
        raise OracleReportError(f"Unsafe artifact filename: {filename!r}")
    root = base_dir.resolve()
    target = (root / str(cid) / dep / filename).resolve()
    if not target.is_relative_to(root):
        raise OracleReportError(f"Resolved artifact path escapes base directory: {target}")
    return target


def _atomic_write_immutable_file(path: Path, expected_bytes: bytes) -> None:
    """Atomically write immutable bytes via temp+fsync+link without overwriting differing content."""
    if path.exists():
        if path.read_bytes() != expected_bytes:
            raise OracleReportError(
                f"Existing immutable oracle artifact {path.name} does not match expected bytes"
            )
        return

    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        with tmp_path.open("wb") as handle:
            handle.write(expected_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            if path.read_bytes() != expected_bytes:
                raise OracleReportError(
                    f"Existing immutable oracle artifact {path.name} does not match expected bytes"
                )
        except (OSError, NotImplementedError):
            if path.exists():
                if path.read_bytes() != expected_bytes:
                    raise OracleReportError(
                        f"Existing immutable oracle artifact {path.name} does not match expected bytes"
                    )
            else:
                os.replace(tmp_path, path)
                if path.read_bytes() != expected_bytes:
                    raise OracleReportError(
                        f"Existing immutable oracle artifact {path.name} does not match expected bytes"
                    )
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def write_immutable_artifacts(
    base_dir: Path,
    *,
    chain_id: int,
    deployment_id: str,
    idempotency_key: str,
    input_bytes: bytes,
    report_bytes: bytes,
) -> tuple[Path, Path]:
    """Atomically persist immutable input/report bytes under base_dir/<chain_id>/<deployment_id>/.

    Uses temp-file + fsync + atomic link so partial files never appear and concurrent writers
    for the same idempotency_key succeed iff their bytes are bit-for-bit identical.
    """
    idem = normalize_sha256_hex(idempotency_key, "idempotency_key")
    input_path, report_path = resolve_artifact_paths(
        base_dir, chain_id=chain_id, deployment_id=deployment_id, idempotency_key=idem
    )
    input_path.parent.mkdir(parents=True, exist_ok=True)

    _atomic_write_immutable_file(input_path, input_bytes)
    _atomic_write_immutable_file(report_path, report_bytes)

    return input_path, report_path


def resolve_safe_artifact_path(
    base_dir: Path,
    *,
    stored_path: str | None,
    chain_id: int,
    deployment_id: str,
    default_filename: str,
    repo_root: Path | None = None,
) -> Path:
    """Resolve a persisted or default artifact path and verify it stays strictly under base_dir."""
    if not stored_path:
        return _safe_scoped_artifact_path(
            base_dir,
            chain_id=chain_id,
            deployment_id=deployment_id,
            filename=default_filename,
        )
    raw = Path(stored_path)
    if not raw.is_absolute():
        if repo_root is None:
            raise OracleReportError(f"Relative artifact path requires repo_root: {stored_path!r}")
        candidate = (repo_root / raw).resolve()
    else:
        candidate = raw.resolve()
    root = base_dir.resolve()
    if not candidate.is_relative_to(root):
        raise OracleReportError(
            f"Stored oracle artifact path escapes oracle_artifacts_dir: {stored_path!r}"
        )
    return candidate


def resolve_artifact_paths(
    base_dir: Path,
    *,
    chain_id: int,
    deployment_id: str,
    idempotency_key: str,
    input_path: str | None = None,
    report_path: str | None = None,
) -> tuple[Path, Path]:
    """Resolve the same scoped input/report pair for writes, repeats and recovery."""
    stem = idempotency_key[:24]
    return (
        resolve_safe_artifact_path(
            base_dir, stored_path=input_path, chain_id=chain_id, deployment_id=deployment_id,
            default_filename=f"input_{stem}.json", repo_root=REPO_ROOT,
        ),
        resolve_safe_artifact_path(
            base_dir, stored_path=report_path, chain_id=chain_id, deployment_id=deployment_id,
            default_filename=f"report_{stem}.json", repo_root=REPO_ROOT,
        ),
    )


def build_audit_input(
    *,
    image_id: int,
    model_sha256: str,
    input_data_hash_hex: str,
    report_hash_hex: str,
    period_start: int,
    period_end: int,
    predicted_requests_scaled: int,
    should_cache: bool,
    report_uri: str,
) -> dict[str, Any]:
    """Build and strictly validate CacheAuditRegistry.AuditInput dictionary against Solidity bounds."""
    img_id = normalize_uint256(image_id, "image_id")
    model_b32 = model_sha256_to_bytes32(model_sha256)
    input_b32 = bytes.fromhex(normalize_sha256_hex(input_data_hash_hex, "input_data_hash_hex"))
    report_b32 = bytes.fromhex(normalize_sha256_hex(report_hash_hex, "report_hash_hex"))
    if input_b32 == b"\x00" * 32 or report_b32 == b"\x00" * 32:
        raise OracleReportError("inputDataHash and reportHash must be non-zero 32-byte digests")
    if isinstance(period_start, bool) or isinstance(period_end, bool):
        raise OracleReportError("periodStart and periodEnd must be integers")
    if not (0 < int(period_start) < int(period_end) <= UINT64_MAX):
        raise OracleReportError("Forecast period must satisfy 0 < periodStart < periodEnd <= uint64 max")
    if isinstance(predicted_requests_scaled, bool) or not (0 <= int(predicted_requests_scaled) <= UINT32_MAX):
        raise OracleReportError(f"predictedRequestsScaled must be in [0, {UINT32_MAX}]")
    if not isinstance(should_cache, bool):
        raise OracleReportError("shouldCache must be bool")
    if not isinstance(report_uri, str) or not report_uri.strip():
        raise OracleReportError("reportURI must be a non-empty string")
    uri_bytes = report_uri.encode("utf-8")
    if len(uri_bytes) > MAX_REPORT_URI_LENGTH:
        raise OracleReportError(
            f"reportURI UTF-8 byte length ({len(uri_bytes)}) exceeds MAX_REPORT_URI_LENGTH ({MAX_REPORT_URI_LENGTH})"
        )

    return {
        "imageId": img_id,
        "modelVersion": model_b32,
        "inputDataHash": input_b32,
        "reportHash": report_b32,
        "periodStart": int(period_start),
        "periodEnd": int(period_end),
        "predictedRequestsScaled": int(predicted_requests_scaled),
        "shouldCache": should_cache,
        "reportURI": report_uri,
    }


def verify_offchain_report_against_audit(
    *,
    report_bytes: bytes,
    onchain_audit: Mapping[str, Any],
    input_bytes: bytes | None = None,
    expected_oracle_address: str | None = None,
    expected_report_uri: str | None = None,
) -> dict[str, Any]:
    """Verify SHA-256 integrity of off-chain report (and optional input) against on-chain AuditRecord."""
    onchain_report_hash = bytes(onchain_audit["report_hash"])
    if not verify_sha256(report_bytes, onchain_report_hash):
        raise OracleReportError("Off-chain report bytes SHA-256 does NOT match on-chain reportHash")

    try:
        parsed = json.loads(report_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OracleReportError(f"Off-chain report is not valid UTF-8 JSON: {exc}") from exc

    if not isinstance(parsed, Mapping):
        raise OracleReportError("Off-chain report JSON root must be an object")

    onchain_input_hash = bytes(onchain_audit["input_data_hash"])
    if input_bytes is not None and not verify_sha256(input_bytes, onchain_input_hash):
        raise OracleReportError("Off-chain input bytes SHA-256 does NOT match on-chain inputDataHash")

    expected_input_hex = "0x" + onchain_input_hash.hex()
    if str(parsed.get("inputDataHash", "")).lower() != expected_input_hex:
        raise OracleReportError("Report inputDataHash does not match on-chain inputDataHash")

    model_info = parsed.get("model", {})
    pred_info = parsed.get("prediction", {})
    cache_info = parsed.get("cachingDecision", {})

    expected_model_b32 = model_sha256_to_bytes32(str(model_info.get("modelSha256", "")))
    checks = [
        ("image_id", int(parsed.get("onchainImageId", -1)) == int(onchain_audit["image_id"])),
        ("model_version", expected_model_b32 == bytes(onchain_audit["model_version"])),
        ("period_start", int(parsed.get("periodStart", -1)) == int(onchain_audit["period_start"])),
        ("period_end", int(parsed.get("periodEnd", -1)) == int(onchain_audit["period_end"])),
        (
            "predicted_requests_scaled",
            int(pred_info.get("predictedRequestsScaled", -1))
            == int(onchain_audit["predicted_requests_scaled"]),
        ),
        ("should_cache", bool(cache_info.get("shouldCache")) == bool(onchain_audit["should_cache"])),
        ("published_at", int(onchain_audit.get("published_at", 0)) > 0),
    ]
    if expected_oracle_address is not None:
        checks.append(
            ("oracle", str(onchain_audit["oracle"]).lower() == expected_oracle_address.strip().lower())
        )
    if expected_report_uri is not None:
        checks.append(("report_uri", str(onchain_audit["report_uri"]) == expected_report_uri))

    mismatches = [field for field, ok in checks if not ok]
    if mismatches:
        raise OracleReportError(
            f"Off-chain report mismatches on-chain AuditRecord fields: {', '.join(mismatches)}"
        )

    return {
        "verified": True,
        "report_sha256": onchain_report_hash.hex(),
        "input_sha256": onchain_input_hash.hex(),
        "audit_id": int(onchain_audit["audit_id"]),
        "model_sha256": expected_model_b32.hex(),
    }
