"""Python Mock Oracle for Lab 2: builds reproducible mock forecast reports and publishes
audits to CacheAuditRegistry via web3.py without real ML training or physical RAM caching.

Encoding conventions (matching docs/lab2/specification.md and CacheAuditRegistry.sol):
  - modelVersion: 1..31 UTF-8 bytes (no embedded 0x00), right-padded with 0x00 to 32 bytes
    (bytes32), strictly equivalent to ethers.encodeBytes32String / decodeBytes32String.
  - predictedRequestsScaled: uint32 fixed-point integer with PREDICTION_SCALE = 100
    (e.g. Decimal("12.45") -> 1245), computed strictly via Decimal without binary floats.
  - JSON serialization: canonical deterministic UTF-8 (sort_keys=True, indent=2, LF newline);
    inputDataHash and reportHash are SHA-256 of the exact saved file bytes.
"""

from __future__ import annotations

import csv
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable

from backend.blockchain_client import (
    DeploymentContext,
    get_active_oracle,
    get_audit_record,
    get_image_record,
    has_oracle_role,
    image_exists,
    load_deployment,
    publish_audit_on_chain,
    register_image_on_chain,
)
from backend.crypto_storage import (
    _safe_child_path,
    create_synthetic_png,
    sha256_bytes,
    sha256_hex,
    verify_sha256,
)
from backend.image_flow import upload_and_register_image
from backend.ipfs_client import (
    DEFAULT_IPFS_API_URL,
    ipfs_add_and_pin,
    ipfs_cat,
    ipfs_version,
)

MOCK_MODEL_VERSION = "mock-v1.0"
REPORT_SCHEMA_VERSION = "1.0"
PREDICTION_SCALE = 100
UINT32_MAX = (1 << 32) - 1
MAX_REPORT_URI_LENGTH = 256
DEFAULT_DATASET_IMAGE_ID = 783
DEFAULT_FORECAST_DATE = "2026-10-05"


class OracleError(RuntimeError):
    """Raised when mock oracle input validation, pre-checks, or verification fails."""


@dataclass(frozen=True)
class MockPublicationResult:
    audit_id: int
    tx_hash: str
    image_id: int
    dataset_image_id: int
    model_version: str
    period_start: int
    period_end: int
    predicted_requests_scaled: int
    should_cache: bool
    input_data_hash_hex: str
    report_hash_hex: str
    report_uri: str
    input_file: Path
    report_file: Path
    oracle_address: str
    published_at: int


def encode_model_version(version: str) -> bytes:
    """Encode a 1..31 UTF-8 byte model version as right-zero-padded bytes32.

    Matches ethers.encodeBytes32String: requires at least one trailing 0x00 byte
    (max 31 UTF-8 bytes) and rejects embedded null bytes.
    """
    raw = version.encode("utf-8")
    if not raw or len(raw) > 31:
        raise ValueError("modelVersion must be 1..31 UTF-8 bytes (compatible with ethers bytes32)")
    if b"\x00" in raw:
        raise ValueError("modelVersion must not contain null bytes")
    return raw.ljust(32, b"\x00")


def decode_model_version(raw: bytes) -> str:
    """Decode a null-terminated right-zero-padded bytes32 model version back to string."""
    if len(raw) != 32:
        raise ValueError("bytes32 modelVersion must be exactly 32 bytes")
    if raw[-1] != 0:
        raise ValueError("bytes32 modelVersion must be null-terminated (ethers bytes32 compatible)")
    stripped = raw.rstrip(b"\x00")
    if not stripped or b"\x00" in stripped:
        raise ValueError("bytes32 modelVersion contains embedded null bytes or is empty")
    return stripped.decode("utf-8")


def scale_predicted_requests(value: Decimal | int | str) -> int:
    """Convert a non-negative Decimal/int/str request forecast to uint32 scaled by 100."""
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError("Use Decimal, int, or str instead of float/bool to avoid rounding errors")
    try:
        dec = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid forecast value: {value!r}") from exc
    if not dec.is_finite() or dec < 0:
        raise ValueError("predictedRequests must be finite and >= 0")

    scaled = int((dec * PREDICTION_SCALE).to_integral_value(rounding=ROUND_HALF_UP))
    if scaled > UINT32_MAX:
        raise ValueError(f"predictedRequestsScaled {scaled} exceeds uint32 max ({UINT32_MAX})")
    return scaled


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    """Serialize a dictionary deterministically to UTF-8 JSON bytes with LF line endings."""
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode(
        "utf-8"
    )


def date_to_utc_period(forecast_date: str) -> tuple[int, int]:
    """Convert an ISO UTC date YYYY-MM-DD to [periodStart, periodEnd) unix timestamps."""
    start_dt = datetime.strptime(forecast_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end_dt = start_dt + timedelta(days=1)
    return int(start_dt.timestamp()), int(end_dt.timestamp())


def extract_dataset_input_features(
    features_csv_path: Path,
    dataset_image_id: int,
    forecast_date: str,
    onchain_image_id: int,
) -> dict[str, Any]:
    """Extract past-only features for (dataset_image_id, forecast_date) without target_count.

    Explicitly maps dataset_image_id to the on-chain ImageRegistry imageId.
    """
    if onchain_image_id <= 0 or dataset_image_id <= 0:
        raise ValueError("onchain_image_id and dataset_image_id must be positive")
    if not features_csv_path.is_file():
        raise FileNotFoundError(f"Dataset features file not found: {features_csv_path}")

    with features_csv_path.open("r", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            if int(row["image_id"]) == dataset_image_id and row["date"] == forecast_date:
                if row["split"] == "warmup" or any(
                    row[col] == "" for col in ("lag1", "lag2", "lag7", "mean7")
                ):
                    raise ValueError(
                        f"Row ({dataset_image_id}, {forecast_date}) lacks full past history"
                    )
                period_start, period_end = date_to_utc_period(forecast_date)
                return {
                    "schemaVersion": REPORT_SCHEMA_VERSION,
                    "datasetFile": "data/processed/daily_features.csv",
                    "datasetImageId": dataset_image_id,
                    "onchainImageId": onchain_image_id,
                    "forecastDate": forecast_date,
                    "split": row["split"],
                    "periodStart": period_start,
                    "periodEnd": period_end,
                    # Strictly past-only features; target_count is intentionally excluded.
                    "features": {
                        "lag1": int(row["lag1"]),
                        "lag2": int(row["lag2"]),
                        "lag7": int(row["lag7"]),
                        "mean7": row["mean7"],
                        "weekday": int(row["weekday"]),
                    },
                }

    raise LookupError(
        f"No row found for dataset_image_id={dataset_image_id}, forecast_date={forecast_date}"
    )


def compute_mock_forecast(input_payload: dict[str, Any], threshold_scaled: int = 500) -> tuple[int, bool]:
    """Deterministic mock forecast from past-only mean7 (no ML training or real caching)."""
    mean7_dec = Decimal(str(input_payload["features"]["mean7"]))
    predicted_scaled = scale_predicted_requests(mean7_dec)
    should_cache = predicted_scaled >= threshold_scaled
    return predicted_scaled, should_cache


def build_and_save_mock_artifacts(
    input_payload: dict[str, Any],
    output_dir: Path,
    model_version: str = MOCK_MODEL_VERSION,
    predicted_requests_scaled: int | None = None,
    should_cache: bool | None = None,
) -> tuple[Path, bytes, Path, bytes, dict[str, Any]]:
    """Persist canonical input JSON and report JSON, hashing exact saved file bytes."""
    onchain_image_id = int(input_payload["onchainImageId"])
    period_start = int(input_payload["periodStart"])
    period_end = int(input_payload["periodEnd"])
    if onchain_image_id <= 0:
        raise ValueError("imageId must be positive")
    if period_start <= 0 or period_start >= period_end:
        raise ValueError("Forecast period must satisfy 0 < periodStart < periodEnd")

    encode_model_version(model_version)  # Validate 1..32 bytes early

    if predicted_requests_scaled is None or should_cache is None:
        auto_scaled, auto_cache = compute_mock_forecast(input_payload)
        scaled = auto_scaled if predicted_requests_scaled is None else predicted_requests_scaled
        cache_flag = auto_cache if should_cache is None else should_cache
    else:
        scaled = predicted_requests_scaled
        cache_flag = should_cache

    if isinstance(scaled, bool) or not isinstance(scaled, int) or not (0 <= scaled <= UINT32_MAX):
        raise ValueError(f"predictedRequestsScaled must be uint32 (0..{UINT32_MAX})")

    output_dir.mkdir(parents=True, exist_ok=True)
    forecast_date = str(input_payload["forecastDate"])
    dataset_image_id = int(input_payload["datasetImageId"])
    stem = f"img{onchain_image_id}_ds{dataset_image_id}_{forecast_date}_{model_version}"

    input_file = _safe_child_path(output_dir, f"input_{stem}", ".json")
    input_file.write_bytes(canonical_json_bytes(input_payload))
    input_hash = sha256_bytes(input_file.read_bytes())

    report_payload = {
        "schemaVersion": REPORT_SCHEMA_VERSION,
        "mode": "mock",
        "scenarioType": "retrospective_demo",
        "mockDisclaimer": (
            "Retrospective Lab 2 mock oracle demonstration replaying a historical date from "
            "the Lab 1 synthetic dataset (not a live next-day forecast relative to publishedAt, "
            "not produced by Random Forest or LightGBM, and not executing physical RAM caching)."
        ),
        "imageId": onchain_image_id,
        "datasetSource": {
            "file": input_payload["datasetFile"],
            "datasetImageId": dataset_image_id,
            "forecastDate": forecast_date,
            "split": input_payload["split"],
        },
        "modelVersion": model_version,
        "periodStart": period_start,
        "periodEnd": period_end,
        "predictionScale": PREDICTION_SCALE,
        "predictedRequestsScaled": scaled,
        "shouldCache": bool(cache_flag),
        "inputDataHash": "0x" + input_hash.hex(),
    }

    report_file = _safe_child_path(output_dir, f"report_{stem}", ".json")
    report_file.write_bytes(canonical_json_bytes(report_payload))
    report_hash = sha256_bytes(report_file.read_bytes())

    return input_file, input_hash, report_file, report_hash, report_payload


def publish_mock_audit(
    ctx: DeploymentContext,
    oracle_address: str,
    input_file: Path,
    input_hash: bytes,
    report_file: Path,
    report_hash: bytes,
    report_payload: dict[str, Any],
    ipfs_add_fn: Callable[[bytes], str],
    publish_fn: Callable[[DeploymentContext, str, dict[str, Any]], tuple[int, str]] = publish_audit_on_chain,
) -> MockPublicationResult:
    """Validate pre-conditions, pin report in IPFS, publish to CacheAuditRegistry, and verify."""
    image_id = int(report_payload["imageId"])
    period_start = int(report_payload["periodStart"])
    period_end = int(report_payload["periodEnd"])
    scaled = int(report_payload["predictedRequestsScaled"])
    should_cache = bool(report_payload["shouldCache"])
    model_version_str = str(report_payload["modelVersion"])
    model_version_b32 = encode_model_version(model_version_str)

    if period_start <= 0 or period_start >= period_end:
        raise OracleError("Invalid forecast period: expected 0 < periodStart < periodEnd")
    if not (0 <= scaled <= UINT32_MAX):
        raise OracleError("predictedRequestsScaled out of uint32 bounds")
    if not image_exists(ctx, image_id):
        raise OracleError(f"Image {image_id} does not exist in ImageRegistry")

    active = get_active_oracle(ctx)
    if active.lower() != oracle_address.lower() or not has_oracle_role(ctx, oracle_address):
        raise OracleError(
            f"Address {oracle_address} is not the active authorized oracle (active={active})"
        )

    # Verify exact saved bytes match computed hashes before publishing off-chain & on-chain.
    if not verify_sha256(input_file.read_bytes(), input_hash):
        raise OracleError("Saved input file bytes do not match inputDataHash")
    report_bytes = report_file.read_bytes()
    if not verify_sha256(report_bytes, report_hash):
        raise OracleError("Saved report file bytes do not match reportHash")

    report_cid = ipfs_add_fn(report_bytes)
    report_uri = f"ipfs://{report_cid}"
    if len(report_uri.encode("utf-8")) > MAX_REPORT_URI_LENGTH:
        raise OracleError("reportURI exceeds MAX_REPORT_URI_LENGTH")

    audit_input = {
        "imageId": image_id,
        "modelVersion": model_version_b32,
        "inputDataHash": input_hash,
        "reportHash": report_hash,
        "periodStart": period_start,
        "periodEnd": period_end,
        "predictedRequestsScaled": scaled,
        "shouldCache": should_cache,
        "reportURI": report_uri,
    }
    audit_id, tx_hash = publish_fn(ctx, oracle_address, audit_input)

    # Read back AuditRecord from blockchain and verify every single field.
    rec = get_audit_record(ctx, audit_id)
    if (
        rec["image_id"] != image_id
        or rec["model_version"] != model_version_b32
        or rec["input_data_hash"] != input_hash
        or rec["report_hash"] != report_hash
        or rec["report_uri"] != report_uri
        or rec["predicted_requests_scaled"] != scaled
        or rec["should_cache"] != should_cache
        or rec["period_start"] != period_start
        or rec["period_end"] != period_end
        or rec["oracle"].lower() != oracle_address.lower()
        or rec["published_at"] <= 0
    ):
        raise OracleError(f"On-chain AuditRecord #{audit_id} does not match submitted values")

    return MockPublicationResult(
        audit_id=audit_id,
        tx_hash=tx_hash,
        image_id=image_id,
        dataset_image_id=int(report_payload["datasetSource"]["datasetImageId"]),
        model_version=model_version_str,
        period_start=period_start,
        period_end=period_end,
        predicted_requests_scaled=scaled,
        should_cache=should_cache,
        input_data_hash_hex="0x" + input_hash.hex(),
        report_hash_hex="0x" + report_hash.hex(),
        report_uri=report_uri,
        input_file=input_file,
        report_file=report_file,
        oracle_address=rec["oracle"],
        published_at=rec["published_at"],
    )


def verify_published_report(
    ctx: DeploymentContext,
    audit_id: int,
    ipfs_cat_fn: Callable[[str], bytes],
    input_file: Path | None = None,
) -> tuple[bool, bytes, dict[str, Any]]:
    """Fetch report by on-chain reportURI, verify SHA-256, and cross-check JSON against AuditRecord."""
    rec = get_audit_record(ctx, audit_id)
    report_uri = rec["report_uri"]
    if not report_uri.startswith("ipfs://"):
        raise OracleError(f"Unsupported reportURI scheme: {report_uri}")
    cid = report_uri.removeprefix("ipfs://")
    fetched_bytes = ipfs_cat_fn(cid)
    report_ok = verify_sha256(fetched_bytes, rec["report_hash"])

    if report_ok:
        try:
            report_obj = json.loads(fetched_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OracleError(f"Published report is not valid UTF-8 JSON: {exc}") from exc

        expected_input_hex = "0x" + rec["input_data_hash"].hex()
        try:
            fields_match = (
                int(report_obj["imageId"]) == rec["image_id"]
                and encode_model_version(str(report_obj["modelVersion"])) == rec["model_version"]
                and int(report_obj["periodStart"]) == rec["period_start"]
                and int(report_obj["periodEnd"]) == rec["period_end"]
                and int(report_obj["predictedRequestsScaled"]) == rec["predicted_requests_scaled"]
                and bool(report_obj["shouldCache"]) == rec["should_cache"]
                and int(report_obj["predictionScale"]) == PREDICTION_SCALE
                and str(report_obj["inputDataHash"]).lower() == expected_input_hex
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise OracleError(f"Published report missing or invalid audit fields: {exc}") from exc

        if not fields_match:
            raise OracleError(
                f"Off-chain JSON report fields do not match on-chain AuditRecord #{audit_id}"
            )

    if input_file is not None and not verify_sha256(input_file.read_bytes(), rec["input_data_hash"]):
        raise OracleError("Saved input file does not match on-chain inputDataHash")
    return report_ok, fetched_bytes, rec


def run_demo() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    deployment_path = repo_root / "runtime" / "local-deployment.json"
    features_csv = repo_root / "data" / "processed" / "daily_features.csv"
    oracle_dir = repo_root / "runtime" / "oracle"
    cold_dir = Path(os.getenv("COLD_STORAGE_DIR", str(repo_root / "runtime" / "cold")))
    keys_dir = Path(os.getenv("FILE_KEYS_DIR", str(repo_root / "runtime" / "keys")))
    ipfs_url = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
    rpc_url = os.getenv("ETHEREUM_RPC_URL")

    ctx = load_deployment(deployment_path, repo_root, rpc_url=rpc_url)
    kubo_ver = ipfs_version(ipfs_url)
    owner = ctx.accounts["owner"]
    oracle = ctx.accounts["oracle"]

    # Ensure a real on-chain imageId exists in ImageRegistry (register if none exists yet).
    if ctx.image_registry.functions.totalImages().call() == 0:
        upload = upload_and_register_image(
            original_bytes=create_synthetic_png(),
            owner_address=owner,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=ipfs_url),
            register_fn=lambda addr, cid, h: register_image_on_chain(ctx, addr, cid, h),
            get_record_fn=lambda img_id: get_image_record(ctx, img_id),
        )
        onchain_image_id = upload.image_id
    else:
        onchain_image_id = 1

    input_payload = extract_dataset_input_features(
        features_csv_path=features_csv,
        dataset_image_id=DEFAULT_DATASET_IMAGE_ID,
        forecast_date=DEFAULT_FORECAST_DATE,
        onchain_image_id=onchain_image_id,
    )
    input_file, input_hash, report_file, report_hash, report_payload = build_and_save_mock_artifacts(
        input_payload=input_payload,
        output_dir=oracle_dir,
        model_version=MOCK_MODEL_VERSION,
    )

    pub = publish_mock_audit(
        ctx=ctx,
        oracle_address=oracle,
        input_file=input_file,
        input_hash=input_hash,
        report_file=report_file,
        report_hash=report_hash,
        report_payload=report_payload,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(
            data, api_url=ipfs_url, filename=report_file.name
        ),
    )

    # Verify original published report from IPFS + saved input file hash
    orig_ok, fetched_report_bytes, rec = verify_published_report(
        ctx=ctx,
        audit_id=pub.audit_id,
        ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=ipfs_url),
        input_file=pub.input_file,
    )
    assert orig_ok is True

    # Tamper a separate in-memory copy of the report (original remains untouched)
    tampered_copy = bytearray(fetched_report_bytes)
    tampered_copy[-2] ^= 0x01
    tampered_bytes = bytes(tampered_copy)
    tampered_ok = verify_sha256(tampered_bytes, rec["report_hash"])
    assert tampered_ok is False

    predicted_display = Decimal(pub.predicted_requests_scaled) / Decimal(PREDICTION_SCALE)
    print("=== Lab 2 Python Mock Oracle Demonstration ===")
    print(f"IPFS Kubo version       : {kubo_ver} ({ipfs_url})")
    print(f"Ethereum chainId        : {ctx.chain_id}")
    print(f"CacheAuditRegistry      : {ctx.cache_audit_registry.address}")
    print(f"Oracle address          : {pub.oracle_address}")
    print(f"On-chain imageId        : {pub.image_id} (mapped from dataset image_id={pub.dataset_image_id})")
    print(f"modelVersion            : {pub.model_version} (mode=mock, scenario=retrospective_demo)")
    print(f"Forecast period (UTC)   : [{pub.period_start}, {pub.period_end}) (retrospective Lab 1 date {DEFAULT_FORECAST_DATE}; not next-day vs publishedAt)")
    print(f"Mock forecast           : {predicted_display:.2f} (scaled={pub.predicted_requests_scaled}, scale={PREDICTION_SCALE})")
    print(f"shouldCache             : {pub.should_cache}")
    print(f"inputDataHash (SHA-256) : {pub.input_data_hash_hex}")
    print(f"reportHash    (SHA-256) : {pub.report_hash_hex}")
    print(f"reportURI               : {pub.report_uri}")
    print(f"transactionHash         : {pub.tx_hash}")
    print(f"auditId                 : {pub.audit_id}")
    print(f"AuditRecord read-back   : VERIFIED (publishedAt={pub.published_at}, oracle={rec['oracle']})")
    print(f"Input file SHA-256      : PASS (MATCH)")
    print(f"Original report SHA-256 : PASS (MATCH: {sha256_hex(fetched_report_bytes)})")
    print(f"Tampered report SHA-256 : FAIL (MISMATCH: {sha256_hex(tampered_bytes)})")


if __name__ == "__main__":
    run_demo()
