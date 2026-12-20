"""Unit and live integration tests for the Lab 2 Python Mock Oracle."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path

import pytest

from backend.blockchain_client import (
    BlockchainError,
    get_active_oracle,
    get_audit_record,
    load_deployment,
    publish_audit_on_chain,
    register_image_on_chain,
    replace_oracle_on_chain,
    set_contract_paused,
)
from backend.crypto_storage import (
    UnsafeStoragePathError,
    create_synthetic_png,
    sha256_bytes,
    verify_sha256,
)
from backend.ipfs_client import DEFAULT_IPFS_API_URL, ipfs_add_and_pin, ipfs_cat, ipfs_version
from oracle.mock_oracle import (
    DEFAULT_DATASET_IMAGE_ID,
    DEFAULT_FORECAST_DATE,
    MOCK_MODEL_VERSION,
    PREDICTION_SCALE,
    UINT32_MAX,
    OracleError,
    build_and_save_mock_artifacts,
    decode_model_version,
    encode_model_version,
    extract_dataset_input_features,
    publish_mock_audit,
    scale_predicted_requests,
    verify_published_report,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
FEATURES_CSV = REPO_ROOT / "data" / "processed" / "daily_features.csv"
DEPLOYMENT_PATH = REPO_ROOT / "runtime" / "local-deployment.json"
IPFS_URL = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
RPC_URL = os.getenv("ETHEREUM_RPC_URL")


# Unit tests (pure local, no Kubo or Hardhat required)


def test_unit_dataset_input_reproducible_and_excludes_target_count(tmp_path: Path) -> None:
    payload1 = extract_dataset_input_features(
        FEATURES_CSV, DEFAULT_DATASET_IMAGE_ID, DEFAULT_FORECAST_DATE, onchain_image_id=42
    )
    payload2 = extract_dataset_input_features(
        FEATURES_CSV, DEFAULT_DATASET_IMAGE_ID, DEFAULT_FORECAST_DATE, onchain_image_id=42
    )
    assert payload1 == payload2
    assert payload1["datasetImageId"] == DEFAULT_DATASET_IMAGE_ID
    assert payload1["onchainImageId"] == 42
    assert "target_count" not in payload1
    assert "target_count" not in payload1["features"]

    f1, h1, r1, rh1, _ = build_and_save_mock_artifacts(payload1, tmp_path / "run1")
    f2, h2, r2, rh2, _ = build_and_save_mock_artifacts(payload2, tmp_path / "run2")

    assert f1.read_bytes() == f2.read_bytes()
    assert h1 == h2 == sha256_bytes(f1.read_bytes())
    assert r1.read_bytes() == r2.read_bytes()
    assert rh1 == rh2 == sha256_bytes(r1.read_bytes())


def test_unit_report_schema_and_tamper_detection(tmp_path: Path) -> None:
    payload = extract_dataset_input_features(
        FEATURES_CSV, DEFAULT_DATASET_IMAGE_ID, DEFAULT_FORECAST_DATE, onchain_image_id=1
    )
    _, input_hash, report_file, report_hash, report_obj = build_and_save_mock_artifacts(
        payload,
        tmp_path,
        model_version=MOCK_MODEL_VERSION,
        predicted_requests_scaled=1245,
        should_cache=True,
    )

    loaded = json.loads(report_file.read_text(encoding="utf-8"))
    assert loaded == report_obj
    assert loaded["mode"] == "mock"
    assert loaded["scenarioType"] == "retrospective_demo"
    assert loaded["modelVersion"] == "mock-v1.0"
    assert loaded["predictionScale"] == PREDICTION_SCALE
    assert loaded["predictedRequestsScaled"] == 1245
    assert loaded["shouldCache"] is True
    assert loaded["inputDataHash"] == "0x" + input_hash.hex()
    assert verify_sha256(report_file.read_bytes(), report_hash) is True

    tampered = bytearray(report_file.read_bytes())
    tampered[0] ^= 0x01
    assert verify_sha256(bytes(tampered), report_hash) is False

    # Reject path traversal in modelVersion when building artifact filenames
    with pytest.raises(UnsafeStoragePathError):
        build_and_save_mock_artifacts(payload, tmp_path, model_version="../escape")


def test_unit_verify_published_report_rejects_json_vs_onchain_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = extract_dataset_input_features(
        FEATURES_CSV, DEFAULT_DATASET_IMAGE_ID, DEFAULT_FORECAST_DATE, onchain_image_id=1
    )
    _, input_hash, report_file, report_hash, _ = build_and_save_mock_artifacts(
        payload, tmp_path, predicted_requests_scaled=1245, should_cache=True
    )
    report_bytes = report_file.read_bytes()

    # Simulate an on-chain record whose reportHash matches the JSON bytes,
    # but whose on-chain shouldCache disagrees with the JSON report body.
    mismatched_record = {
        "audit_id": 1,
        "image_id": 1,
        "model_version": encode_model_version(MOCK_MODEL_VERSION),
        "input_data_hash": input_hash,
        "report_hash": report_hash,
        "period_start": payload["periodStart"],
        "period_end": payload["periodEnd"],
        "predicted_requests_scaled": 1245,
        "should_cache": False,  # Disagrees with report JSON (True)
        "oracle": "0x0000000000000000000000000000000000000099",
        "published_at": 1795882285,
        "report_uri": "ipfs://bafymismatched001",
    }
    monkeypatch.setattr("oracle.mock_oracle.get_audit_record", lambda _ctx, _id: mismatched_record)

    with pytest.raises(OracleError, match="do not match on-chain AuditRecord"):
        verify_published_report(
            ctx=None,  # type: ignore[arg-type]
            audit_id=1,
            ipfs_cat_fn=lambda _cid: report_bytes,
        )


def test_unit_scaling_zero_forecast_false_cache_and_uint32_bounds(tmp_path: Path) -> None:
    assert scale_predicted_requests(Decimal("12.45")) == 1245
    assert scale_predicted_requests(Decimal("0")) == 0
    assert scale_predicted_requests(0) == 0
    assert scale_predicted_requests("0.00") == 0

    with pytest.raises(TypeError):
        scale_predicted_requests(12.45)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        scale_predicted_requests(Decimal("-0.01"))
    with pytest.raises(ValueError):
        scale_predicted_requests(Decimal(UINT32_MAX + 1) / Decimal(PREDICTION_SCALE))

    payload = extract_dataset_input_features(
        FEATURES_CSV, DEFAULT_DATASET_IMAGE_ID, DEFAULT_FORECAST_DATE, onchain_image_id=1
    )
    _, _, report_file, _, report_obj = build_and_save_mock_artifacts(
        payload,
        tmp_path,
        predicted_requests_scaled=0,
        should_cache=False,
    )
    assert report_obj["predictedRequestsScaled"] == 0
    assert report_obj["shouldCache"] is False
    assert report_file.is_file()

    with pytest.raises(ValueError):
        build_and_save_mock_artifacts(payload, tmp_path, predicted_requests_scaled=UINT32_MAX + 1, should_cache=True)


def test_unit_model_version_encoding_and_invalid_period_rejection(tmp_path: Path) -> None:
    encoded = encode_model_version("mock-v1.0")
    assert len(encoded) == 32
    assert decode_model_version(encoded) == "mock-v1.0"

    # Strict ethers.encodeBytes32String equivalence: 31 UTF-8 bytes allowed, 32 bytes rejected
    ascii_31 = "a" * 31
    assert decode_model_version(encode_model_version(ascii_31)) == ascii_31
    assert encode_model_version(ascii_31)[-1] == 0

    utf8_30 = "б" * 15  # 30 UTF-8 bytes
    assert decode_model_version(encode_model_version(utf8_30)) == utf8_30

    for invalid_version in ("", "a" * 32, "a" * 33, "б" * 16, "bad\x00ver"):
        with pytest.raises(ValueError):
            encode_model_version(invalid_version)

    with pytest.raises(ValueError):
        decode_model_version(b"a" * 32)  # Not null-terminated
    with pytest.raises(ValueError):
        decode_model_version(b"a\x00b" + b"\x00" * 29)  # Embedded null byte

    payload = extract_dataset_input_features(
        FEATURES_CSV, DEFAULT_DATASET_IMAGE_ID, DEFAULT_FORECAST_DATE, onchain_image_id=1
    )
    bad_period = {**payload, "periodEnd": payload["periodStart"]}
    with pytest.raises(ValueError):
        build_and_save_mock_artifacts(bad_period, tmp_path)

    zero_start = {**payload, "periodStart": 0}
    with pytest.raises(ValueError):
        build_and_save_mock_artifacts(zero_start, tmp_path)


def test_unit_failed_publication_transaction_never_reports_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = extract_dataset_input_features(
        FEATURES_CSV, DEFAULT_DATASET_IMAGE_ID, DEFAULT_FORECAST_DATE, onchain_image_id=1
    )
    input_file, input_hash, report_file, report_hash, report_obj = build_and_save_mock_artifacts(
        payload, tmp_path
    )

    oracle_addr = "0x0000000000000000000000000000000000000099"
    monkeypatch.setattr("oracle.mock_oracle.image_exists", lambda _ctx, _id: True)
    monkeypatch.setattr("oracle.mock_oracle.get_active_oracle", lambda _ctx: oracle_addr)
    monkeypatch.setattr("oracle.mock_oracle.has_oracle_role", lambda _ctx, _addr: True)

    def failing_publish(_ctx, _sender, _audit_input):
        raise BlockchainError("Transaction reverted with status=0")

    with pytest.raises(BlockchainError, match="status=0"):
        publish_mock_audit(
            ctx=None,  # type: ignore[arg-type]
            oracle_address=oracle_addr,
            input_file=input_file,
            input_hash=input_hash,
            report_file=report_file,
            report_hash=report_hash,
            report_payload=report_obj,
            ipfs_add_fn=lambda _b: "bafymockcid123",
            publish_fn=failing_publish,
        )


# Live integration tests (real native Kubo 0.43.1 + local Hardhat Network)


@pytest.fixture(scope="module")
def live_oracle_env():
    assert ipfs_version(IPFS_URL) == "0.43.1"
    ctx = load_deployment(DEPLOYMENT_PATH, REPO_ROOT, rpc_url=RPC_URL)
    owner = ctx.accounts["owner"]
    enc_cid = ipfs_add_and_pin(create_synthetic_png() + b"-oracle-it", api_url=IPFS_URL)
    onchain_image_id, _ = register_image_on_chain(
        ctx, owner, enc_cid, sha256_bytes(create_synthetic_png())
    )
    return ctx, onchain_image_id


def test_integration_publish_and_verify_original_and_tampered_report(
    live_oracle_env, tmp_path: Path
) -> None:
    ctx, onchain_image_id = live_oracle_env
    oracle = get_active_oracle(ctx)

    input_payload = extract_dataset_input_features(
        FEATURES_CSV,
        dataset_image_id=89,
        forecast_date="2026-10-06",
        onchain_image_id=onchain_image_id,
    )
    in_file, in_hash, rep_file, rep_hash, rep_obj = build_and_save_mock_artifacts(
        input_payload, tmp_path / "audit1", model_version=MOCK_MODEL_VERSION
    )

    pub = publish_mock_audit(
        ctx=ctx,
        oracle_address=oracle,
        input_file=in_file,
        input_hash=in_hash,
        report_file=rep_file,
        report_hash=rep_hash,
        report_payload=rep_obj,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL, filename=rep_file.name),
    )

    ok, fetched, rec = verify_published_report(
        ctx, pub.audit_id, lambda cid: ipfs_cat(cid, api_url=IPFS_URL), input_file=in_file
    )
    assert ok is True
    assert rec["oracle"].lower() == oracle.lower()
    assert rec["image_id"] == onchain_image_id

    tampered = bytearray(fetched)
    tampered[5] ^= 0xFF
    assert verify_sha256(bytes(tampered), rec["report_hash"]) is False


def test_integration_negative_pause_and_atomic_oracle_replacement(
    live_oracle_env, tmp_path: Path
) -> None:
    ctx, onchain_image_id = live_oracle_env
    admin = ctx.accounts["admin"]
    pauser = ctx.accounts["pauser"]
    buyer = ctx.accounts["buyer"]
    initial_oracle = get_active_oracle(ctx)
    replacement_oracle = ctx.accounts["deployer"]
    assert replacement_oracle.lower() != initial_oracle.lower()

    # Publish baseline record #1 for this test
    payload1 = extract_dataset_input_features(
        FEATURES_CSV,
        dataset_image_id=142,
        forecast_date="2026-10-07",
        onchain_image_id=onchain_image_id,
    )
    in1, ih1, rep1, rh1, obj1 = build_and_save_mock_artifacts(
        payload1, tmp_path / "base", model_version=MOCK_MODEL_VERSION
    )
    pub1 = publish_mock_audit(
        ctx=ctx,
        oracle_address=initial_oracle,
        input_file=in1,
        input_hash=ih1,
        report_file=rep1,
        report_hash=rh1,
        report_payload=obj1,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL, filename=rep1.name),
    )
    rec1_before = get_audit_record(ctx, pub1.audit_id)

    # 1. Unauthorized caller (buyer) rejected by pre-check and on-chain
    with pytest.raises(OracleError):
        publish_mock_audit(
            ctx=ctx,
            oracle_address=buyer,
            input_file=in1,
            input_hash=ih1,
            report_file=rep1,
            report_hash=rh1,
            report_payload=obj1,
            ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL),
        )

    raw_input = {
        "imageId": onchain_image_id,
        "modelVersion": encode_model_version(MOCK_MODEL_VERSION),
        "inputDataHash": ih1,
        "reportHash": rh1,
        "periodStart": pub1.period_start,
        "periodEnd": pub1.period_end,
        "predictedRequestsScaled": pub1.predicted_requests_scaled,
        "shouldCache": pub1.should_cache,
        "reportURI": pub1.report_uri,
    }
    with pytest.raises(BlockchainError) as unauth_exc:
        publish_audit_on_chain(ctx, buyer, raw_input)
    assert unauth_exc.value.error_name == "AccessControlUnauthorizedAccount"

    # 2. Duplicate reportHash rejected on-chain with exact Solidity error DuplicateReport
    with pytest.raises(BlockchainError) as dup_exc:
        publish_audit_on_chain(ctx, initial_oracle, raw_input)
    assert dup_exc.value.error_name == "DuplicateReport"

    # 3. Publication blocked during pause; replaceOracle allowed during pause
    payload2 = extract_dataset_input_features(
        FEATURES_CSV,
        dataset_image_id=142,
        forecast_date="2026-10-08",
        onchain_image_id=onchain_image_id,
    )
    in2, ih2, rep2, rh2, obj2 = build_and_save_mock_artifacts(
        payload2, tmp_path / "next", model_version=MOCK_MODEL_VERSION
    )

    set_contract_paused(ctx, ctx.cache_audit_registry, pauser, True)
    try:
        with pytest.raises(BlockchainError) as pause_exc:
            publish_mock_audit(
                ctx=ctx,
                oracle_address=initial_oracle,
                input_file=in2,
                input_hash=ih2,
                report_file=rep2,
                report_hash=rh2,
                report_payload=obj2,
                ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL),
            )
        assert pause_exc.value.error_name == "EnforcedPause"

        replace_oracle_on_chain(ctx, admin, replacement_oracle)
        assert get_active_oracle(ctx).lower() == replacement_oracle.lower()
    finally:
        set_contract_paused(ctx, ctx.cache_audit_registry, pauser, False)

    # 4. Old oracle rejected after replacement; new oracle publishes successfully
    with pytest.raises(BlockchainError) as old_oracle_exc:
        publish_audit_on_chain(ctx, initial_oracle, {**raw_input, "reportHash": rh2})
    assert old_oracle_exc.value.error_name == "AccessControlUnauthorizedAccount"

    pub2 = publish_mock_audit(
        ctx=ctx,
        oracle_address=replacement_oracle,
        input_file=in2,
        input_hash=ih2,
        report_file=rep2,
        report_hash=rh2,
        report_payload=obj2,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL, filename=rep2.name),
    )
    assert pub2.audit_id == pub1.audit_id + 1
    assert pub2.oracle_address.lower() == replacement_oracle.lower()

    # 5. Historical record remains immutable with initial oracle address
    assert get_audit_record(ctx, pub1.audit_id) == rec1_before

    # Restore initial oracle for clean local environment
    replace_oracle_on_chain(ctx, admin, initial_oracle)
    assert get_active_oracle(ctx).lower() == initial_oracle.lower()
