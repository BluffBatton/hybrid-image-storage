"""Automated tests for the Real ML Oracle Service (LAB3-07).

Covers:
- Unit & security tests (verified LightGBM lgbm_11 loading, tamper rejection, canonical JSON,
  bytes32 SHA-256 encoding, uint32 scaling, safe deployment_id, local-only chain guard,
  synthetic_demo vs live_runtime separation, explicit should_cache contract).
- Real PostgreSQL 18.7 fault-injection & reliability tests (transient IPFS/RPC errors,
  lost RPC response after broadcast, crash between COMMIT and broadcast, restart recovery,
  stale lease rejection, retry exhaustion before broadcast, reconciliation at max_attempts,
  paused contract vs missing ORACLE_ROLE, tamper detection).
- Live E2E integration test against real PostgreSQL 18.7 + IPFS Kubo + Hardhat Network
  (CacheAuditRegistry, real LightGBM inference, TreeSHAP, IPFS pin, EIP-1559 local signing,
  isModelRegistered == True, 11-field AuditRecord verification, and idempotent repeat run).
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from eth_account import Account
from web3 import Web3

from backend.blockchain_client import (
    DeploymentContext,
    LOCAL_CHAIN_ID,
    SEPOLIA_CHAIN_ID,
    get_active_oracle,
    get_audit_record,
    get_manifest_path,
    load_deployment,
    load_env_file,
    register_image_on_chain,
)
from backend.crypto_storage import (
    create_synthetic_png,
    encrypt_image,
    save_cold_copy,
    sha256_bytes,
)
from backend.db import (
    StateTransitionError,
    assert_test_database_url,
    get_connection,
    get_oracle_job,
    init_test_schema,
    insert_image,
    mark_oracle_job_prepared,
    mark_oracle_job_submitted,
    record_access_log,
    truncate_test_tables,
)
from backend.ipfs_client import (
    DEFAULT_IPFS_API_URL,
    IpfsError,
    ipfs_add_and_pin,
    ipfs_cat,
    ipfs_version,
)
from ml.config import DEFAULT_ARTIFACTS_DIR, DEFAULT_TRUSTED_MANIFEST_PATH, REPO_ROOT
from ml.persistence import ModelIntegrityError
from oracle.preparation import (
    EXPECTED_PRODUCTION_MODEL_SHA256,
    OracleDecisionConflictError,
    OraclePreparationError,
    extract_synthetic_demo_features,
    load_verified_oracle_forecaster,
)
from oracle.reports import (
    MAX_REPORT_URI_LENGTH,
    OracleReportError,
    UINT32_MAX,
    build_audit_input,
    build_input_payload,
    build_report_payload,
    canonical_json_bytes,
    model_sha256_to_bytes32,
    scale_prediction_to_uint32,
    validate_safe_deployment_id,
    verify_offchain_report_against_audit,
)
from oracle.service import (
    OracleService,
    OracleServiceError,
    SignedAuditTransaction,
    _is_model_registered,
)

# Standard Hardhat local account #3 private key (publicly known Hardhat test key,
# strictly restricted to chainId=31337 localhost tests; never used on public networks).
HARDHAT_ORACLE_ADDRESS = "0x90F79bf6EB2c4f870365E785982E1f101E93b906"
HARDHAT_ORACLE_KEY = (
    "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6"
)
OWNER_ADDR = "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65"
REG_ADDR = "0x5FbDB2315678afecb367f032d93F642f64180aa3"
AUDIT_ADDR = "0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0"
DEP_TEST = "hardhat-lab3-07-test"
HASH_ORIG = "a" * 64


def _resolve_test_db_url() -> str:
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / ".env")
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL is not set; start local PostgreSQL 18 first.")
    assert_test_database_url(url)
    return url


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = _resolve_test_db_url()
    params = assert_test_database_url(url)
    with get_connection(url) as conn:
        init_test_schema(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return url


@pytest.fixture()
def clean_db(test_db_url: str) -> str:
    params = assert_test_database_url(test_db_url)
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return test_db_url


@pytest.fixture(scope="session")
def verified_forecaster():
    return load_verified_oracle_forecaster()


def _make_fake_ctx(
    *,
    chain_id: int = LOCAL_CHAIN_ID,
    audit_id_to_emit: int = 1,
) -> Any:
    """Minimal DeploymentContext stub for controlled fault-injection tests against real PostgreSQL."""
    abi_path = REPO_ROOT / "contracts" / "artifacts" / "contracts" / "CacheAuditRegistry.sol" / "CacheAuditRegistry.json"
    abi = json.loads(abi_path.read_text(encoding="utf-8"))["abi"]

    class _FakeAuditEvent:
        def process_receipt(self, receipt, errors=None):
            aid = receipt.get("_emitted_audit_id", audit_id_to_emit)
            if aid is None:
                return []
            ev = {
                "address": receipt.get("to", AUDIT_ADDR),
                "transactionHash": receipt.get("transactionHash"),
                "args": {"auditId": aid},
            }
            if "_emitted_image_id" in receipt:
                ev["args"]["imageId"] = receipt["_emitted_image_id"]
            if "_emitted_report_hash" in receipt:
                ev["args"]["reportHash"] = receipt["_emitted_report_hash"]
            return [ev]

        def get_logs(self, from_block=0, argument_filters=None):
            return []

    audit_contract = SimpleNamespace(
        address=AUDIT_ADDR,
        abi=abi,
        events=SimpleNamespace(AuditPublished=lambda: _FakeAuditEvent()),
    )
    img_contract = SimpleNamespace(address=REG_ADDR)
    return SimpleNamespace(
        w3=Web3(),
        chain_id=chain_id,
        image_registry=img_contract,
        access_payment=SimpleNamespace(address="0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512"),
        cache_audit_registry=audit_contract,
        accounts={"oracle": HARDHAT_ORACLE_ADDRESS},
        network_name="localhost",
    )


def _make_deterministic_signed_tx(nonce: int, salt: bytes = b"\x01") -> SignedAuditTransaction:
    acct = Account.from_key(HARDHAT_ORACLE_KEY)
    tx = {
        "type": 2,
        "chainId": LOCAL_CHAIN_ID,
        "nonce": nonce,
        "to": Web3.to_checksum_address(AUDIT_ADDR),
        "value": 0,
        "gas": 250_000,
        "maxPriorityFeePerGas": 1_000_000_000,
        "maxFeePerGas": 2_000_000_000,
        "data": salt,
    }
    signed = acct.sign_transaction(tx)
    raw = bytes(signed.raw_transaction)
    tx_hash = "0x" + Web3.keccak(raw).hex().removeprefix("0x").lower()
    return SignedAuditTransaction(
        tx_hash=tx_hash,
        tx_nonce=nonce,
        signed_raw_tx_hex="0x" + raw.hex(),
        signer_address=acct.address,
        to_address=Web3.to_checksum_address(AUDIT_ADDR),
        chain_id=LOCAL_CHAIN_ID,
    )


def _seed_pg_image(
    db_url: str,
    *,
    image_id: int = 1,
    dataset_image_id: int | None = 783,
    registered_at: datetime | None = None,
    deployment_id: str = DEP_TEST,
    registry_address: str = REG_ADDR,
    size_bytes: int = 128,
    encrypted_size_bytes: int = 161,
    cid: str | None = None,
    original_hash: str = HASH_ORIG,
    cold_path: str | None = None,
) -> dict:
    """Test-only fixture helper for isolated unit/fault-injection tests (never used with fake sizes in live E2E)."""
    resolved_cid = cid or f"bafybeioraclefixture{image_id}"
    resolved_cold = cold_path or f"runtime/cold/{LOCAL_CHAIN_ID}/{deployment_id}/fixture_{resolved_cid}.enc"
    with get_connection(db_url) as conn:
        return insert_image(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=deployment_id,
            registry_address=registry_address,
            image_id=image_id,
            owner_address=OWNER_ADDR,
            title=f"Oracle Fixture Image #{image_id}",
            mime_type="image/png",
            size_bytes=size_bytes,
            encrypted_size_bytes=encrypted_size_bytes,
            cid=resolved_cid,
            original_hash=original_hash,
            cold_path=resolved_cold,
            dataset_image_id=dataset_image_id,
            registered_at=registered_at or datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc),
        )


# ---------------------------------------------------------------------------
# 1. Unit & Security Tests (model integrity, JSON, bytes32, scaling, guards)
# ---------------------------------------------------------------------------


def test_verified_model_loading_and_tampered_artifact_rejection(tmp_path: Path, verified_forecaster) -> None:
    assert verified_forecaster.model_sha256 == EXPECTED_PRODUCTION_MODEL_SHA256
    assert verified_forecaster.model_version_bytes32 == bytes.fromhex(EXPECTED_PRODUCTION_MODEL_SHA256)
    assert len(verified_forecaster.model_version_bytes32) == 32

    # Tamper 1 byte of copied LightGBM artifact -> MUST fail before joblib.load.
    copied = tmp_path / "artifacts"
    (copied / "models").mkdir(parents=True)
    for rel in ("models/lightgbm_best.joblib", "model_manifest.json", "calibration.json"):
        shutil.copy2(DEFAULT_ARTIFACTS_DIR / rel, copied / rel)
    model_file = copied / "models" / "lightgbm_best.joblib"
    raw = bytearray(model_file.read_bytes())
    raw[-1] ^= 0xFF
    model_file.write_bytes(bytes(raw))

    with pytest.raises(ModelIntegrityError):
        load_verified_oracle_forecaster(
            artifacts_dir=copied,
            trusted_manifest_path=DEFAULT_TRUSTED_MANIFEST_PATH,
        )


def test_canonical_json_bytes32_scaling_bounds_and_tamper_detection(verified_forecaster) -> None:
    # bytes32 must be raw 32 bytes (NOT 64 ASCII bytes).
    b32 = model_sha256_to_bytes32(EXPECTED_PRODUCTION_MODEL_SHA256)
    assert len(b32) == 32
    assert b32.hex() == EXPECTED_PRODUCTION_MODEL_SHA256

    # Scaling & uint32 bounds
    assert scale_prediction_to_uint32(Decimal("13.36970768474754")) == 1337
    assert scale_prediction_to_uint32(0.0) == 0
    with pytest.raises(OracleReportError):
        scale_prediction_to_uint32(-0.01)
    with pytest.raises(OracleReportError):
        scale_prediction_to_uint32(float("nan"))
    with pytest.raises(OracleReportError):
        scale_prediction_to_uint32(UINT32_MAX)  # * 100 overflows uint32

    # Safe deployment_id blocks traversal
    for bad_dep in ("../evil", "a/b", "a\\b", "..", "", "bad dep"):
        with pytest.raises(OracleReportError):
            validate_safe_deployment_id(bad_dep)

    # Deterministic JSON rejects NaN/Inf and excludes reportHash/secrets/paths.
    with pytest.raises(OracleReportError):
        canonical_json_bytes({"x": float("nan")})

    demo_feats = extract_synthetic_demo_features(dataset_image_id=783, forecast_date=date(2026, 10, 5))
    pred = verified_forecaster.predict_one(demo_feats["features"], include_interval=True, include_shap=True)
    in_payload = build_input_payload(
        chain_id=LOCAL_CHAIN_ID,
        deployment_id=DEP_TEST,
        image_registry_address=REG_ADDR,
        audit_registry_address=AUDIT_ADDR,
        onchain_image_id=1,
        mode="synthetic_demo",
        feature_source="synthetic_demo_dataset",
        forecast_date=date(2026, 10, 5),
        features=demo_feats["features"],
        dataset_image_id=783,
    )
    in_bytes_1 = canonical_json_bytes(in_payload)
    in_bytes_2 = canonical_json_bytes(in_payload)
    assert in_bytes_1 == in_bytes_2
    in_hash_hex = sha256_bytes(in_bytes_1).hex()

    # Refuses should_cache=None (never silently coerces to False).
    with pytest.raises(OracleReportError, match="explicit bool"):
        build_report_payload(
            input_payload=in_payload,
            input_data_hash_hex=in_hash_hex,
            model_id=verified_forecaster.model_id,
            config_id=verified_forecaster.config_id,
            algorithm=verified_forecaster.algorithm,
            model_sha256=verified_forecaster.model_sha256,
            prediction_result=pred,
            should_cache=None,  # type: ignore[arg-type]
            decision_source="operator_demo",
        )

    rep_payload = build_report_payload(
        input_payload=in_payload,
        input_data_hash_hex=in_hash_hex,
        model_id=verified_forecaster.model_id,
        config_id=verified_forecaster.config_id,
        algorithm=verified_forecaster.algorithm,
        model_sha256=verified_forecaster.model_sha256,
        prediction_result=pred,
        should_cache=True,
        decision_source="operator_demo",
    )
    assert "reportHash" not in rep_payload
    rep_bytes = canonical_json_bytes(rep_payload)
    rep_hash_bytes = sha256_bytes(rep_bytes)

    # AuditInput rejects oversized URI (> 256 bytes)
    with pytest.raises(OracleReportError, match="MAX_REPORT_URI_LENGTH"):
        build_audit_input(
            image_id=1,
            model_sha256=EXPECTED_PRODUCTION_MODEL_SHA256,
            input_data_hash_hex=in_hash_hex,
            report_hash_hex=rep_hash_bytes.hex(),
            period_start=in_payload["periodStart"],
            period_end=in_payload["periodEnd"],
            predicted_requests_scaled=rep_payload["prediction"]["predictedRequestsScaled"],
            should_cache=True,
            report_uri="ipfs://" + "a" * MAX_REPORT_URI_LENGTH,
        )

    # Off-chain tamper detection against AuditRecord
    fake_onchain = {
        "audit_id": 1,
        "image_id": 1,
        "model_version": b32,
        "input_data_hash": bytes.fromhex(in_hash_hex),
        "report_hash": rep_hash_bytes,
        "period_start": in_payload["periodStart"],
        "period_end": in_payload["periodEnd"],
        "predicted_requests_scaled": rep_payload["prediction"]["predictedRequestsScaled"],
        "should_cache": True,
        "oracle": HARDHAT_ORACLE_ADDRESS,
        "published_at": 1791200000,
        "report_uri": "ipfs://bafytestcid",
    }
    verified = verify_offchain_report_against_audit(
        report_bytes=rep_bytes,
        input_bytes=in_bytes_1,
        onchain_audit=fake_onchain,
        expected_oracle_address=HARDHAT_ORACLE_ADDRESS,
        expected_report_uri="ipfs://bafytestcid",
    )
    assert verified["verified"] is True

    # Mutating 1 byte of report JSON triggers tamper detection.
    tampered = rep_bytes.replace(b'"shouldCache": true', b'"shouldCache": false')
    with pytest.raises(OracleReportError, match="does NOT match on-chain reportHash"):
        verify_offchain_report_against_audit(report_bytes=tampered, onchain_audit=fake_onchain)

    # Rejects TEST dates in synthetic_demo by default.
    with pytest.raises(OraclePreparationError, match="VAL_SELECT"):
        extract_synthetic_demo_features(dataset_image_id=783, forecast_date=date(2026, 10, 19))


def test_refuses_public_network_and_mismatched_signer_key(clean_db: str, verified_forecaster, tmp_path: Path) -> None:
    sepolia_ctx = _make_fake_ctx(chain_id=SEPOLIA_CHAIN_ID)
    with pytest.raises(OracleServiceError, match="refuses non-local chainId"):
        OracleService(
            database_url=clean_db,
            deployment_ctx=sepolia_ctx,
            deployment_id="sepolia-v1",
            oracle_address=HARDHAT_ORACLE_ADDRESS,
            oracle_private_key=HARDHAT_ORACLE_KEY,
            forecaster=verified_forecaster,
            oracle_artifacts_dir=tmp_path,
        )

    local_ctx = _make_fake_ctx(chain_id=LOCAL_CHAIN_ID)
    with pytest.raises(OracleServiceError, match="does not match expected oracle address"):
        OracleService(
            database_url=clean_db,
            deployment_ctx=local_ctx,
            deployment_id=DEP_TEST,
            oracle_address=OWNER_ADDR,
            oracle_private_key=HARDHAT_ORACLE_KEY,
            forecaster=verified_forecaster,
            oracle_artifacts_dir=tmp_path,
        )


# ---------------------------------------------------------------------------
# 2. Reliability & Fault-Injection Tests (Real PostgreSQL 18.7 + controlled doubles)
# ---------------------------------------------------------------------------


def test_fault_injection_ipfs_retry_and_exhaustion_before_broadcast(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=783)
    _seed_pg_image(clean_db, image_id=2, dataset_image_id=784)
    ctx = _make_fake_ctx(audit_id_to_emit=1)
    t0 = datetime(2026, 10, 10, 10, 0, tzinfo=timezone.utc)

    # Scenario A: IPFS fails once transiently, then succeeds on retry with identical bytes.
    ipfs_calls: list[bytes] = []

    def flaky_ipfs(data: bytes, _name: str) -> str:
        ipfs_calls.append(data)
        if len(ipfs_calls) == 1:
            raise IpfsError("Temporary Kubo 503")
        return "bafybeiflakyrecovered"

    signed_tx = _make_deterministic_signed_tx(nonce=0)
    published_audits: dict[bytes, tuple[int, dict]] = {}

    def fake_broadcast(raw_tx: bytes) -> str:
        return signed_tx.tx_hash

    def fake_wait_receipt(tx_hash: str, _timeout: int) -> dict:
        return {"status": 1, "transactionHash": bytes.fromhex(tx_hash[2:]), "_emitted_audit_id": 1}

    def make_service(ipfs_fn, audit_store):
        return OracleService(
            database_url=clean_db,
            deployment_ctx=ctx,
            deployment_id=DEP_TEST,
            oracle_address=HARDHAT_ORACLE_ADDRESS,
            oracle_private_key=HARDHAT_ORACLE_KEY,
            forecaster=verified_forecaster,
            oracle_artifacts_dir=tmp_path / "oracle_out",
            ipfs_add_fn=ipfs_fn,
            broadcast_fn=fake_broadcast,
            wait_receipt_fn=fake_wait_receipt,
            get_audit_id_fn=lambda h: audit_store.get(h, (0, None))[0],
            get_audit_record_fn=lambda aid: next(rec for a, rec in audit_store.values() if a == aid),
            is_model_registered_fn=lambda b32: b32 == verified_forecaster.model_version_bytes32,
            is_paused_fn=lambda: False,
            check_oracle_role_fn=lambda _a: True,
            image_exists_fn=lambda _i: True,
            get_pending_nonce_fn=lambda _a: 0,
            sign_tx_fn=lambda audit_in, nonce: (
                audit_store.__setitem__(
                    audit_in["reportHash"],
                    (
                        1,
                        {
                            "audit_id": 1,
                            "image_id": audit_in["imageId"],
                            "model_version": audit_in["modelVersion"],
                            "input_data_hash": audit_in["inputDataHash"],
                            "report_hash": audit_in["reportHash"],
                            "period_start": audit_in["periodStart"],
                            "period_end": audit_in["periodEnd"],
                            "predicted_requests_scaled": audit_in["predictedRequestsScaled"],
                            "should_cache": audit_in["shouldCache"],
                            "oracle": HARDHAT_ORACLE_ADDRESS,
                            "published_at": 1791200000,
                            "report_uri": audit_in["reportURI"],
                        },
                    ),
                ),
                signed_tx,
            )[1],
        )

    svc = make_service(flaky_ipfs, published_audits)
    prep = svc.request_audit(
        onchain_image_id=1,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=783,
        max_attempts=3,
    )
    # First attempt hits transient IPFS error -> stays pending, attempts=1.
    r1 = svc.process_next_job(now=t0)
    assert r1 is not None and r1.status == "pending" and "IPFS error" in (r1.error or "")

    # Retry after backoff succeeds with identical report bytes!
    r2 = svc.process_next_job(now=t0 + timedelta(seconds=10))
    assert r2 is not None and r2.status == "confirmed" and r2.audit_id == 1
    assert len(ipfs_calls) == 2 and ipfs_calls[0] == ipfs_calls[1]

    # Scenario B: Persistent IPFS failure exhausts max_attempts=2 -> failed_permanent before broadcast.
    svc_fail = make_service(lambda _d, _n: (_ for _ in ()).throw(IpfsError("Kubo down")), {})
    svc_fail.request_audit(
        onchain_image_id=2,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=False,
        decision_source="operator_demo",
        dataset_image_id=784,
        max_attempts=2,
    )
    e1 = svc_fail.process_next_job(now=t0 + timedelta(seconds=20))
    assert e1 is not None and e1.status == "pending"
    e2 = svc_fail.process_next_job(now=t0 + timedelta(seconds=40))
    assert e2 is not None and e2.status == "failed_permanent"


def test_fault_injection_crash_before_broadcast_lost_rpc_and_reconcile_at_max_attempts(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Tests:
    1) Crash between DB COMMIT of signed_raw_tx_hex and broadcast -> restarted worker rebroadcasts exact same tx!
    2) Lost RPC response after broadcast (at attempts == max_attempts == 1) -> reconciled via getAuditId without duplicate tx!
    3) Stale lease rejection after lease expiry!
    """
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=783)
    _seed_pg_image(clean_db, image_id=2, dataset_image_id=784)
    ctx = _make_fake_ctx(audit_id_to_emit=1)
    t0 = datetime(2026, 10, 10, 11, 0, tzinfo=timezone.utc)

    # --- Case 1: Crash between COMMIT(submitted) and broadcast -> exact same signed_raw_tx_hex rebroadcast ---
    signed_tx_1 = _make_deterministic_signed_tx(nonce=5, salt=b"\x11")
    broadcast_payloads: list[bytes] = []
    chain_audits: dict[bytes, tuple[int, dict]] = {}
    pending_audit_record: dict[str, Any] = {}

    def crash_then_succeed_broadcast(raw_bytes: bytes) -> str:
        broadcast_payloads.append(raw_bytes)
        if len(broadcast_payloads) == 1:
            raise ConnectionError("Simulated crash before RPC received broadcast")
        # On rebroadcast, tx lands on-chain.
        chain_audits[pending_audit_record["report_hash"]] = (1, dict(pending_audit_record))
        return signed_tx_1.tx_hash

    def make_sign_fn(stx, audit_id_num):
        def _sign(audit_in, nonce):
            pending_audit_record.clear()
            pending_audit_record.update(
                {
                    "audit_id": audit_id_num,
                    "image_id": audit_in["imageId"],
                    "model_version": audit_in["modelVersion"],
                    "input_data_hash": audit_in["inputDataHash"],
                    "report_hash": audit_in["reportHash"],
                    "period_start": audit_in["periodStart"],
                    "period_end": audit_in["periodEnd"],
                    "predicted_requests_scaled": audit_in["predictedRequestsScaled"],
                    "should_cache": audit_in["shouldCache"],
                    "oracle": HARDHAT_ORACLE_ADDRESS,
                    "published_at": 1791200001,
                    "report_uri": audit_in["reportURI"],
                }
            )
            return stx

        return _sign

    svc1 = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        worker_id="worker-crash-1",
        oracle_artifacts_dir=tmp_path / "out1",
        lease_seconds=60,
        ipfs_add_fn=lambda _d, _n: "bafybeicrashcase1",
        broadcast_fn=crash_then_succeed_broadcast,
        wait_receipt_fn=lambda tx_h, _t: {"status": 1, "transactionHash": bytes.fromhex(tx_h[2:]), "_emitted_audit_id": 1},
        get_receipt_fn=lambda _tx_h: None,
        get_tx_fn=lambda _tx_h: None,  # Not in mempool yet!
        get_audit_id_fn=lambda h: chain_audits.get(h, (0, None))[0],
        get_audit_record_fn=lambda aid: next(rec for a, rec in chain_audits.values() if a == aid),
        is_model_registered_fn=lambda _b: True,
        is_paused_fn=lambda: False,
        check_oracle_role_fn=lambda _a: True,
        image_exists_fn=lambda _i: True,
        get_pending_nonce_fn=lambda _a: 5,
        sign_tx_fn=make_sign_fn(signed_tx_1, 1),
    )
    prep1 = svc1.request_audit(
        onchain_image_id=1,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=783,
        max_attempts=1,  # Hits attempts == max_attempts immediately on submit!
    )
    res_crash = svc1.process_next_job(now=t0)
    assert res_crash is not None
    assert res_crash.status == "submitted"  # NEVER failed_permanent when outcome unknown!
    assert res_crash.tx_hash == signed_tx_1.tx_hash
    assert res_crash.tx_nonce == 5

    # Restarted worker (fresh OracleService, different worker_id) recovers & rebroadcasts EXACT SAME raw bytes!
    svc1_restarted = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        worker_id="worker-restarted-2",
        oracle_artifacts_dir=tmp_path / "out1",
        lease_seconds=60,
        ipfs_add_fn=lambda _d, _n: "bafybeicrashcase1",
        broadcast_fn=crash_then_succeed_broadcast,
        wait_receipt_fn=lambda tx_h, _t: {"status": 1, "transactionHash": bytes.fromhex(tx_h[2:]), "_emitted_audit_id": 1},
        get_receipt_fn=lambda _tx_h: None,
        get_tx_fn=lambda _tx_h: None,
        get_audit_id_fn=lambda h: chain_audits.get(h, (0, None))[0],
        get_audit_record_fn=lambda aid: next(rec for a, rec in chain_audits.values() if a == aid),
        is_model_registered_fn=lambda _b: True,
        is_paused_fn=lambda: False,
        check_oracle_role_fn=lambda _a: True,
        image_exists_fn=lambda _i: True,
        get_pending_nonce_fn=lambda _a: 99,  # Must NEVER be called for rebroadcast!
        sign_tx_fn=lambda _a, _n: (_ for _ in ()).throw(AssertionError("Must not re-sign submitted tx")),
    )
    res_rec = svc1_restarted.process_next_job(now=t0 + timedelta(seconds=30))
    assert res_rec is not None and res_rec.status == "confirmed" and res_rec.audit_id == 1
    assert len(broadcast_payloads) == 2
    assert broadcast_payloads[0] == broadcast_payloads[1]  # Exact same signed raw tx bytes!

    # --- Case 2: Lost RPC response AFTER successful broadcast (mined on-chain!) -> zero duplicate broadcast ---
    signed_tx_2 = _make_deterministic_signed_tx(nonce=6, salt=b"\x22")
    broadcast_count_2 = 0
    chain_audits_2: dict[bytes, tuple[int, dict]] = {}
    ctx2 = _make_fake_ctx(audit_id_to_emit=2)

    def broadcast_mined_then_timeout(raw_bytes: bytes) -> str:
        nonlocal broadcast_count_2
        broadcast_count_2 += 1
        # Transaction actually lands on-chain, then RPC drops before returning!
        chain_audits_2[pending_audit_record["report_hash"]] = (2, dict(pending_audit_record))
        raise TimeoutError("RPC connection reset after broadcast accepted")

    svc2 = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx2,
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        worker_id="worker-lost-rpc",
        oracle_artifacts_dir=tmp_path / "out2",
        ipfs_add_fn=lambda _d, _n: "bafybeilostrpc2",
        broadcast_fn=broadcast_mined_then_timeout,
        get_audit_id_fn=lambda h: chain_audits_2.get(h, (0, None))[0],
        find_audit_tx_fn=lambda aid: signed_tx_2.tx_hash if aid == 2 else None,
        get_receipt_fn=lambda tx_h: (
            {
                "status": 1,
                "to": AUDIT_ADDR,
                "transactionHash": bytes.fromhex(tx_h[2:]),
                "_emitted_audit_id": 2,
            }
            if tx_h.lower() == signed_tx_2.tx_hash.lower()
            else None
        ),
        get_audit_record_fn=lambda aid: next(rec for a, rec in chain_audits_2.values() if a == aid),
        is_model_registered_fn=lambda _b: True,
        is_paused_fn=lambda: False,
        check_oracle_role_fn=lambda _a: True,
        image_exists_fn=lambda _i: True,
        get_pending_nonce_fn=lambda _a: 6,
        sign_tx_fn=make_sign_fn(signed_tx_2, 2),
    )
    svc2.request_audit(
        onchain_image_id=2,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=False,
        decision_source="operator_demo",
        dataset_image_id=784,
        max_attempts=1,  # Reconciles even at attempts == max_attempts!
    )
    lost_res = svc2.process_next_job(now=t0 + timedelta(minutes=1))
    assert lost_res is not None and lost_res.status == "submitted"
    assert broadcast_count_2 == 1

    # Reconcile via getAuditId(reportHash): MUST confirm WITHOUT calling broadcast a second time!
    reconciled = svc2.process_next_job(now=t0 + timedelta(minutes=2))
    assert reconciled is not None and reconciled.status == "confirmed"
    assert reconciled.audit_id == 2
    assert reconciled.reconciled_existing is True
    assert broadcast_count_2 == 1  # Strictly NO duplicate broadcast!

    # --- Case 3: Transient RPC error before broadcast -> retry & succeed, plus stale lease rejection ---
    _seed_pg_image(clean_db, image_id=3, dataset_image_id=785)
    signed_tx_3 = _make_deterministic_signed_tx(nonce=7, salt=b"\x33")
    chain_audits_3: dict[bytes, tuple[int, dict]] = {}
    rpc_checks = 0

    def flaky_rpc_get_audit_id(h: bytes) -> int:
        nonlocal rpc_checks
        rpc_checks += 1
        if rpc_checks == 1:
            raise ConnectionError("Transient RPC 502 before broadcast")
        return chain_audits_3.get(h, (0, None))[0]

    def broadcast_ok_3(raw_bytes: bytes) -> str:
        chain_audits_3[pending_audit_record["report_hash"]] = (3, dict(pending_audit_record))
        return signed_tx_3.tx_hash

    svc3 = OracleService(
        database_url=clean_db,
        deployment_ctx=_make_fake_ctx(audit_id_to_emit=3),
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        worker_id="worker-rpc-flaky",
        oracle_artifacts_dir=tmp_path / "out3",
        ipfs_add_fn=lambda _d, _n: "bafybeirpcretry3",
        broadcast_fn=broadcast_ok_3,
        wait_receipt_fn=lambda tx_h, _t: {"status": 1, "transactionHash": bytes.fromhex(tx_h[2:]), "_emitted_audit_id": 3},
        get_audit_id_fn=flaky_rpc_get_audit_id,
        get_audit_record_fn=lambda aid: next(rec for a, rec in chain_audits_3.values() if a == aid),
        is_model_registered_fn=lambda _b: True,
        is_paused_fn=lambda: False,
        check_oracle_role_fn=lambda _a: True,
        image_exists_fn=lambda _i: True,
        get_pending_nonce_fn=lambda _a: 7,
        sign_tx_fn=make_sign_fn(signed_tx_3, 3),
    )
    prep3 = svc3.request_audit(
        onchain_image_id=3,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=785,
        max_attempts=3,
    )
    # First attempt pinned report to IPFS then hit transient RPC error before signing -> stays prepared with backoff
    r_rpc_fail = svc3.process_next_job(now=t0 + timedelta(minutes=3))
    assert r_rpc_fail is not None and r_rpc_fail.status == "prepared"
    assert "RPC getAuditId error" in (r_rpc_fail.error or "")

    # Stale lease rejection: claim with worker-old, let lease expire, reclaim with worker-new,
    # then verify worker-old cannot mutate the job with its stale lease_token!
    from backend.db import claim_next_oracle_job

    with get_connection(clean_db) as conn:
        old_claim = claim_next_oracle_job(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=DEP_TEST,
            audit_registry_address=AUDIT_ADDR,
            worker_id="worker-old",
            lease_seconds=10,
            now=t0 + timedelta(minutes=4),
        )
        assert old_claim is not None and old_claim["job_id"] == prep3.job["job_id"]
        new_claim = claim_next_oracle_job(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=DEP_TEST,
            audit_registry_address=AUDIT_ADDR,
            worker_id="worker-new",
            lease_seconds=10,
            now=t0 + timedelta(minutes=4, seconds=20),
        )
        assert new_claim is not None and new_claim["lease_token"] != old_claim["lease_token"]
        with pytest.raises(StateTransitionError, match="stale lease|lease"):
            mark_oracle_job_submitted(
                conn,
                job_id=prep3.job["job_id"],
                chain_id=LOCAL_CHAIN_ID,
                deployment_id=DEP_TEST,
                audit_registry_address=AUDIT_ADDR,
                worker_id="worker-old",
                lease_token=old_claim["lease_token"],
                tx_hash=signed_tx_3.tx_hash,
                tx_nonce=7,
                signed_raw_tx_hex=signed_tx_3.signed_raw_tx_hex,
                now=t0 + timedelta(minutes=4, seconds=25),
            )
        conn.commit()

    # After worker-new's lease expires (default svc3 lease_seconds=300 -> +10m > +4m20s+5m), svc3 confirms cleanly!
    r_rpc_ok = svc3.process_next_job(now=t0 + timedelta(minutes=10))
    assert r_rpc_ok is not None and r_rpc_ok.status == "confirmed" and r_rpc_ok.audit_id == 3


def test_fault_injection_paused_contract_and_missing_oracle_role(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=783)
    _seed_pg_image(clean_db, image_id=2, dataset_image_id=784)
    ctx = _make_fake_ctx()
    t0 = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)

    # Paused contract -> blocked_paused (distinct from failed_permanent!)
    svc_paused = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "paused",
        ipfs_add_fn=lambda _d, _n: "bafybeipaused1",
        get_audit_id_fn=lambda _h: 0,
        is_paused_fn=lambda: True,
        check_oracle_role_fn=lambda _a: True,
        image_exists_fn=lambda _i: True,
    )
    svc_paused.request_audit(
        onchain_image_id=1,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=783,
    )
    res_paused = svc_paused.process_next_job(now=t0)
    assert res_paused is not None and res_paused.status == "blocked_paused"

    # Missing ORACLE_ROLE -> failed_permanent
    svc_no_role = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "norole",
        ipfs_add_fn=lambda _d, _n: "bafybeinorole2",
        get_audit_id_fn=lambda _h: 0,
        is_paused_fn=lambda: False,
        check_oracle_role_fn=lambda _a: False,
        image_exists_fn=lambda _i: True,
    )
    svc_no_role.request_audit(
        onchain_image_id=2,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=False,
        decision_source="operator_demo",
        dataset_image_id=784,
    )
    res_no_role = svc_no_role.process_next_job(now=t0 + timedelta(seconds=5))
    assert res_no_role is not None and res_no_role.status == "failed_permanent"
    assert "ORACLE_ROLE" in (res_no_role.error or "")


def test_live_runtime_vs_synthetic_demo_isolation_and_cold_start(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Verifies live_runtime reads PostgreSQL access_log (with cold-start), never mixes with synthetic_demo."""
    # Image 1: full 7-day history in live_runtime
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=None, registered_at=datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc))
    # Image 2: newly registered -> cold-start
    _seed_pg_image(clean_db, image_id=2, dataset_image_id=None, registered_at=datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc))

    with get_connection(clean_db) as conn:
        for day_offset, cnt in ((7, 2), (2, 1), (1, 3)):
            for i in range(cnt):
                record_access_log(
                    conn,
                    chain_id=LOCAL_CHAIN_ID,
                    deployment_id=DEP_TEST,
                    registry_address=REG_ADDR,
                    image_id=1,
                    requester_address=OWNER_ADDR,
                    request_type="user",
                    status="success",
                    source="ipfs",
                    duration_ms=10,
                    bytes_served=4096,
                    timestamp=datetime(2026, 10, 10 - day_offset, 10, i, tzinfo=timezone.utc),
                )

    ctx = _make_fake_ctx()
    svc = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "live",
    )
    now_utc = datetime(2026, 10, 10, 0, 5, tzinfo=timezone.utc)

    prep_full = svc.request_audit(
        onchain_image_id=1,
        mode="live_runtime",
        forecast_date=date(2026, 10, 10),
        should_cache=True,
        decision_source="cache_planner",
        now=now_utc,
    )
    assert prep_full.input_payload["featureSource"] == "live_runtime"
    assert prep_full.input_payload["features"]["lag1"] == 3
    assert prep_full.input_payload["historyMetadata"]["isColdStart"] is False
    assert prep_full.report_payload["cachingDecision"]["decisionSource"] == "cache_planner"

    prep_cold = svc.request_audit(
        onchain_image_id=2,
        mode="live_runtime",
        forecast_date=date(2026, 10, 10),
        should_cache=False,
        decision_source="operator_demo",
        now=now_utc,
    )
    assert prep_cold.input_payload["featureSource"] == "live_runtime_cold_start"
    assert prep_cold.input_payload["historyMetadata"]["isColdStart"] is True
    assert prep_cold.input_payload["historyMetadata"]["availableHistoryDays"] == 1


# ---------------------------------------------------------------------------
# 2b. LAB3-07R Targeted Reliability Hardening Regression Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["prediction", "report"])
def test_failed_forecast_or_report_leaves_no_job_or_artifacts(
    clean_db: str, verified_forecaster, tmp_path: Path, monkeypatch, failure: str
) -> None:
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=783)
    service = OracleService(
        database_url=clean_db,
        deployment_ctx=_make_fake_ctx(),
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path,
    )

    def fail(*args, **kwargs):
        raise RuntimeError(f"failed {failure}")

    if failure == "prediction":
        monkeypatch.setattr(verified_forecaster, "predict_one", fail)
    else:
        monkeypatch.setattr("oracle.preparation.build_report_payload", fail)

    with pytest.raises(RuntimeError, match=f"failed {failure}"):
        service.request_audit(
            onchain_image_id=1, dataset_image_id=783, mode="synthetic_demo",
            forecast_date=date(2026, 10, 5), should_cache=True, decision_source="operator_demo",
        )
    assert not list(tmp_path.rglob("*.json"))
    with get_connection(clean_db) as conn, conn.cursor() as cur:
        cur.execute("SELECT (SELECT count(*) FROM ml_forecasts) AS forecasts, "
                    "(SELECT count(*) FROM oracle_jobs) AS jobs")
        assert cur.fetchone() == {"forecasts": 0, "jobs": 0}


def test_regression_artifact_save_failure_concurrent_request_and_decision_conflict(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Finding 1: atomic artifact persistence before DB commit, concurrent requests,
    explicit decision conflict rejection, and strict refusal of approximate reconstruction."""
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=783)
    _seed_pg_image(clean_db, image_id=2, dataset_image_id=784)
    ctx = _make_fake_ctx()
    t0 = datetime(2026, 10, 10, 14, 0, tzinfo=timezone.utc)

    # 1) Failure while persisting immutable artifacts -> DB transaction rolls back (ZERO orphan rows!).
    def failing_writer(*_args, **_kwargs):
        raise OSError("Simulated disk full during immutable artifact save")

    svc_fail_write = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "artifacts",
        artifact_writer_fn=failing_writer,
    )
    with pytest.raises(OSError, match="Simulated disk full"):
        svc_fail_write.request_audit(
            onchain_image_id=1,
            mode="synthetic_demo",
            forecast_date=date(2026, 10, 5),
            should_cache=True,
            decision_source="operator_demo",
            dataset_image_id=783,
        )
    with get_connection(clean_db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM oracle_jobs")
            assert int(cur.fetchone()["n"]) == 0
            cur.execute("SELECT COUNT(*) AS n FROM ml_forecasts")
            assert int(cur.fetchone()["n"]) == 0

    # 2) 4 concurrent identical request_audit calls -> exactly 1 ml_forecasts row, 1 oracle_jobs row!
    svc = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "artifacts",
    )

    def _call_req(_idx: int):
        return svc.request_audit(
            onchain_image_id=1,
            mode="synthetic_demo",
            forecast_date=date(2026, 10, 5),
            should_cache=True,
            decision_source="operator_demo",
            dataset_image_id=783,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_call_req, range(4)))

    assert sum(1 for r in results if r.created) == 1
    assert len({r.job["job_id"] for r in results}) == 1
    assert len({r.forecast["forecast_id"] for r in results}) == 1
    assert results[0].job["report_hash"] == results[0].report_hash_hex
    assert results[0].job["input_path"] is not None
    assert results[0].job["report_path"] is not None
    with get_connection(clean_db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM oracle_jobs")
            assert int(cur.fetchone()["n"]) == 1
            cur.execute("SELECT COUNT(*) AS n FROM ml_forecasts")
            assert int(cur.fetchone()["n"]) == 1

    # 3) Conflicting repeat request (changed should_cache or decision_source) -> explicit error!
    with pytest.raises(OracleDecisionConflictError, match="refusing conflicting repeat request"):
        svc.request_audit(
            onchain_image_id=1,
            mode="synthetic_demo",
            forecast_date=date(2026, 10, 5),
            should_cache=False,
            decision_source="operator_demo",
            dataset_image_id=783,
        )
    with pytest.raises(OracleDecisionConflictError, match="refusing conflicting repeat request"):
        svc.request_audit(
            onchain_image_id=1,
            mode="synthetic_demo",
            forecast_date=date(2026, 10, 5),
            should_cache=True,
            decision_source="cache_planner",
            dataset_image_id=783,
        )

    # 4) Missing on-disk report -> worker strictly refuses approximate reconstruction!
    rep_file = Path(results[0].job["report_path"])
    assert rep_file.is_file()
    original_rep_bytes = rep_file.read_bytes()
    rep_file.unlink()
    missing_res = svc.process_job(results[0].job["job_id"], now=t0)
    assert missing_res is not None
    assert missing_res.status == "failed_permanent"
    assert "refusing approximate reconstruction" in (missing_res.error or "")

    # 5) Tampered on-disk report (SHA-256 differs from pre-committed report_hash) -> fail-closed!
    prep2 = svc.request_audit(
        onchain_image_id=2,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=784,
    )
    rep_file_2 = Path(prep2.job["report_path"])
    rep_file_2.write_bytes(rep_file_2.read_bytes() + b" ")
    tampered_res = svc.process_job(prep2.job["job_id"], now=t0 + timedelta(seconds=5))
    assert tampered_res is not None
    assert tampered_res.status == "failed_permanent"
    assert "SHA-256 does not match oracle_jobs.report_hash" in (tampered_res.error or "")
    # Keep unused variable referenced cleanly
    assert len(original_rep_bytes) > 0


def test_regression_two_independent_oracle_instances_cross_process_lock_and_nonce_safety(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Finding 2: two completely independent OracleService instances serialize via PostgreSQL
    advisory lock and NEVER allocate the same nonce simultaneously."""
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=783)
    _seed_pg_image(clean_db, image_id=2, dataset_image_id=784)
    ctx = _make_fake_ctx()
    t0 = datetime(2026, 10, 10, 15, 0, tzinfo=timezone.utc)

    allocated_nonces: list[tuple[str, int]] = []
    alloc_guard = threading.Lock()
    entered_sign_event = threading.Event()

    def make_instance(worker_name: str, signed_tx: SignedAuditTransaction) -> OracleService:
        def slow_sign(_audit_in, nonce: int) -> SignedAuditTransaction:
            with alloc_guard:
                allocated_nonces.append((worker_name, nonce))
            entered_sign_event.set()
            # Hold the signer advisory lock briefly so the second independent instance contends on it!
            time.sleep(0.15)
            return signed_tx

        def hold_broadcast(_raw: bytes) -> str:
            # Simulate lost RPC response so the tx stays in 'submitted' state!
            raise TimeoutError("Simulated pending tx in flight")

        return OracleService(
            database_url=clean_db,
            deployment_ctx=ctx,
            deployment_id=DEP_TEST,
            oracle_address=HARDHAT_ORACLE_ADDRESS,
            oracle_private_key=HARDHAT_ORACLE_KEY,
            forecaster=verified_forecaster,
            worker_id=worker_name,
            oracle_artifacts_dir=tmp_path / "shared_artifacts",
            ipfs_add_fn=lambda _d, name: f"bafybei{name[:16].replace('_', '')}",
            broadcast_fn=hold_broadcast,
            get_audit_id_fn=lambda _h: 0,
            is_paused_fn=lambda: False,
            check_oracle_role_fn=lambda _a: True,
            image_exists_fn=lambda _i: True,
            get_pending_nonce_fn=lambda _a: 10,  # Both would see nonce 10 if unlocked!
            sign_tx_fn=slow_sign,
        )

    tx_a = _make_deterministic_signed_tx(nonce=10, salt=b"\xa1")
    tx_b = _make_deterministic_signed_tx(nonce=10, salt=b"\xb2")
    svc_a = make_instance("independent-worker-A", tx_a)
    svc_b = make_instance("independent-worker-B", tx_b)

    prep_a = svc_a.request_audit(
        onchain_image_id=1,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=783,
    )
    prep_b = svc_b.request_audit(
        onchain_image_id=2,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=False,
        decision_source="operator_demo",
        dataset_image_id=784,
    )

    def run_a():
        return svc_a.process_job(prep_a.job["job_id"], now=t0)

    def run_b():
        entered_sign_event.wait(timeout=2.0)
        return svc_b.process_job(prep_b.job["job_id"], now=t0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(run_a)
        fut_b = pool.submit(run_b)
        res_a = fut_a.result()
        res_b = fut_b.result()

    # Strictly ONE instance allocated nonce 10 and submitted; the second deferred with 0 attempts consumed!
    assert len(allocated_nonces) == 1
    assert res_a is not None and res_a.status == "submitted" and res_a.tx_nonce == 10
    assert res_b is not None and res_b.status == "prepared"
    assert "Deferring nonce allocation" in (res_b.error or "")
    with get_connection(clean_db) as conn:
        job_b = get_oracle_job(
            conn,
            job_id=prep_b.job["job_id"],
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=DEP_TEST,
            audit_registry_address=AUDIT_ADDR,
        )
        assert job_b is not None and job_b["attempts"] == 0


def test_regression_reconcile_rejects_mismatched_tx_hash_and_recovers_rpc_errors(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Finding 3: when existing_audit_id > 0, never trust persisted tx_hash blindly;
    verify actual AuditPublished tx/receipt and survive RPC errors during reconciliation."""
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=783)
    _seed_pg_image(clean_db, image_id=2, dataset_image_id=784)
    t0 = datetime(2026, 10, 10, 16, 0, tzinfo=timezone.utc)

    # Case A: Submitted job has persisted tx_A, but on-chain Audit #5 was emitted by tx_B!
    tx_a = _make_deterministic_signed_tx(nonce=20, salt=b"\xaa")
    tx_b = _make_deterministic_signed_tx(nonce=21, salt=b"\xbb")
    tx_a_receipt: dict[str, Any] = {"val": None}
    chain_audits: dict[bytes, tuple[int, dict[str, Any]]] = {}

    def make_rec(audit_id: int, img_id: int, prep: Any, rep_uri: str) -> dict[str, Any]:
        rep = prep.report_payload
        return {
            "audit_id": audit_id,
            "image_id": img_id,
            "model_version": bytes.fromhex(EXPECTED_PRODUCTION_MODEL_SHA256),
            "input_data_hash": bytes.fromhex(prep.input_data_hash_hex),
            "report_hash": bytes.fromhex(prep.report_hash_hex),
            "period_start": int(rep["periodStart"]),
            "period_end": int(rep["periodEnd"]),
            "predicted_requests_scaled": int(rep["prediction"]["predictedRequestsScaled"]),
            "should_cache": bool(rep["cachingDecision"]["shouldCache"]),
            "oracle": HARDHAT_ORACLE_ADDRESS,
            "published_at": 1791200010,
            "report_uri": rep_uri,
        }

    svc_a = OracleService(
        database_url=clean_db,
        deployment_ctx=_make_fake_ctx(audit_id_to_emit=5),
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "rec_a",
        ipfs_add_fn=lambda _d, _n: "bafybeimismatchtx5",
        broadcast_fn=lambda _raw: (_ for _ in ()).throw(TimeoutError("Lost broadcast")),
        get_audit_id_fn=lambda h: chain_audits.get(h, (0, None))[0],
        find_audit_tx_fn=lambda aid: tx_b.tx_hash if aid == 5 else None,
        get_receipt_fn=lambda th: (
            {
                "status": 1,
                "to": AUDIT_ADDR,
                "transactionHash": bytes.fromhex(tx_b.tx_hash[2:]),
                "_emitted_audit_id": 5,
                "_emitted_image_id": 1,
            }
            if th.lower() == tx_b.tx_hash.lower()
            else tx_a_receipt["val"]
        ),
        get_audit_record_fn=lambda aid: next(rec for a, rec in chain_audits.values() if a == aid),
        is_model_registered_fn=lambda _b: True,
        is_paused_fn=lambda: False,
        check_oracle_role_fn=lambda _a: True,
        image_exists_fn=lambda _i: True,
        get_pending_nonce_fn=lambda _a: 20,
        sign_tx_fn=lambda _ai, _n: tx_a,
    )
    prep_a = svc_a.request_audit(
        onchain_image_id=1,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=783,
    )
    # First run signs & commits tx_A, broadcast drops -> job is 'submitted' with tx_A.
    r1 = svc_a.process_job(prep_a.job["job_id"], now=t0)
    assert r1 is not None and r1.status == "submitted" and r1.tx_hash == tx_a.tx_hash

    # Now audit #5 appears on-chain from a DIFFERENT tx_B (while tx_A has no receipt)!
    chain_audits[bytes.fromhex(prep_a.report_hash_hex)] = (5, make_rec(5, 1, prep_a, "ipfs://bafybeimismatchtx5"))
    r2 = svc_a.process_job(prep_a.job["job_id"], now=t0 + timedelta(seconds=30))
    assert r2 is not None
    assert r2.status == "submitted"  # MUST NOT mark confirmed with wrong tx_A!
    assert r2.audit_id is None
    assert "Tx hash mismatch" in (r2.error or "")

    # If tx_A is subsequently confirmed reverted (status=0), job moves cleanly to failed_permanent (never confirmed!).
    tx_a_receipt["val"] = {"status": 0, "to": AUDIT_ADDR, "transactionHash": bytes.fromhex(tx_a.tx_hash[2:])}
    r3 = svc_a.process_job(prep_a.job["job_id"], now=t0 + timedelta(minutes=2))
    assert r3 is not None and r3.status == "failed_permanent" and "reverted on-chain" in (r3.error or "")

    # Case B: 'prepared' job with existing_audit_id > 0 survives RPC errors on log lookup, receipt, and getAudit!
    tx_c = _make_deterministic_signed_tx(nonce=22, salt=b"\xcc")
    phase = {"step": 0}
    chain_audits_2: dict[bytes, tuple[int, dict[str, Any]]] = {}

    def flaky_find_tx(aid: int) -> str | None:
        phase["step"] += 1
        if phase["step"] == 1:
            raise ConnectionError("RPC logs timeout")
        return tx_c.tx_hash if aid == 6 else None

    def flaky_get_receipt(th: str):
        if phase["step"] == 2:
            raise ConnectionError("RPC receipt timeout")
        if th.lower() == tx_c.tx_hash.lower():
            return {
                "status": 1,
                "to": AUDIT_ADDR,
                "transactionHash": bytes.fromhex(tx_c.tx_hash[2:]),
                "_emitted_audit_id": 6,
                "_emitted_image_id": 2,
            }
        return None

    def flaky_get_audit(aid: int):
        if phase["step"] == 3:
            raise ConnectionError("RPC getAudit timeout")
        return next(rec for a, rec in chain_audits_2.values() if a == aid)

    svc_b = OracleService(
        database_url=clean_db,
        deployment_ctx=_make_fake_ctx(audit_id_to_emit=6),
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "rec_b",
        ipfs_add_fn=lambda _d, _n: "bafybeireconcile6",
        get_audit_id_fn=lambda h: chain_audits_2.get(h, (0, None))[0],
        find_audit_tx_fn=flaky_find_tx,
        get_receipt_fn=flaky_get_receipt,
        get_audit_record_fn=flaky_get_audit,
        is_model_registered_fn=lambda _b: True,
        is_paused_fn=lambda: False,
        check_oracle_role_fn=lambda _a: True,
        image_exists_fn=lambda _i: True,
    )
    prep_b = svc_b.request_audit(
        onchain_image_id=2,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=False,
        decision_source="operator_demo",
        dataset_image_id=784,
        max_attempts=5,
    )
    chain_audits_2[bytes.fromhex(prep_b.report_hash_hex)] = (6, make_rec(6, 2, prep_b, "ipfs://bafybeireconcile6"))

    # Step 1 (log RPC error) -> stays prepared, lease released
    rb1 = svc_b.process_job(prep_b.job["job_id"], now=t0 + timedelta(minutes=3))
    assert rb1 is not None and rb1.status == "prepared" and "AuditPublished log lookup error" in (rb1.error or "")
    # Step 2 (receipt RPC error) -> stays prepared, lease released
    rb2 = svc_b.process_job(prep_b.job["job_id"], now=t0 + timedelta(minutes=4))
    assert rb2 is not None and rb2.status == "prepared" and "get_receipt error" in (rb2.error or "")
    # Step 3 (getAudit RPC error) -> stays prepared, lease released
    rb3 = svc_b.process_job(prep_b.job["job_id"], now=t0 + timedelta(minutes=5))
    assert rb3 is not None and rb3.status == "prepared" and "getAudit(6) error" in (rb3.error or "")
    # Step 4 (all RPC healthy) -> confirms cleanly with actual verified tx_c!
    rb4 = svc_b.process_job(prep_b.job["job_id"], now=t0 + timedelta(minutes=6))
    assert rb4 is not None and rb4.status == "confirmed" and rb4.audit_id == 6
    assert rb4.tx_hash == tx_c.tx_hash and rb4.reconciled_existing is True


def test_regression_queue_priority_non_consuming_defer_pause_resume_and_targeted_job(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Findings 4 & 5:
    - Waiting for another submitted tx does NOT consume attempts (even at max_attempts=1).
    - claim_next_oracle_job prioritizes submitted reconciliation over older pending/prepared jobs.
    - blocked_paused resumes cleanly after unpause without altering immutable report hash/URI.
    - process_job(target_job_id) processes ONLY the requested job (never an unrelated queue head).
    """
    _seed_pg_image(clean_db, image_id=1, dataset_image_id=783)
    _seed_pg_image(clean_db, image_id=2, dataset_image_id=784)
    _seed_pg_image(clean_db, image_id=3, dataset_image_id=785)
    t0 = datetime(2026, 10, 10, 17, 0, tzinfo=timezone.utc)

    paused_flag = {"paused": False}
    chain_audits: dict[bytes, tuple[int, dict[str, Any]]] = {}
    tx_map: dict[int, SignedAuditTransaction] = {
        1: _make_deterministic_signed_tx(nonce=30, salt=b"\x01"),
        2: _make_deterministic_signed_tx(nonce=31, salt=b"\x02"),
        3: _make_deterministic_signed_tx(nonce=32, salt=b"\x03"),
    }
    audit_by_img: dict[int, int] = {1: 11, 2: 12, 3: 13}
    drop_broadcast_for_img: set[int] = {2}
    pending_rec_by_tx: dict[str, tuple[int, dict[str, Any]]] = {}

    def sign_fn(audit_in, _nonce):
        img = int(audit_in["imageId"])
        aid = audit_by_img[img]
        stx = tx_map[img]
        pending_rec_by_tx[stx.tx_hash] = (
            aid,
            {
                "audit_id": aid,
                "image_id": img,
                "model_version": audit_in["modelVersion"],
                "input_data_hash": audit_in["inputDataHash"],
                "report_hash": audit_in["reportHash"],
                "period_start": audit_in["periodStart"],
                "period_end": audit_in["periodEnd"],
                "predicted_requests_scaled": audit_in["predictedRequestsScaled"],
                "should_cache": audit_in["shouldCache"],
                "oracle": HARDHAT_ORACLE_ADDRESS,
                "published_at": 1791200020,
                "report_uri": audit_in["reportURI"],
            },
        )
        return stx

    def broadcast_fn(raw_bytes: bytes) -> str:
        th = "0x" + Web3.keccak(raw_bytes).hex().removeprefix("0x").lower()
        aid, rec = pending_rec_by_tx[th]
        if rec["image_id"] in drop_broadcast_for_img:
            raise TimeoutError("Simulated broadcast drop leaving job submitted")
        chain_audits[rec["report_hash"]] = (aid, rec)
        return th

    def wait_rcpt(th: str, _timeout: int):
        aid, rec = pending_rec_by_tx[th]
        return {
            "status": 1,
            "to": AUDIT_ADDR,
            "transactionHash": bytes.fromhex(th[2:]),
            "_emitted_audit_id": aid,
            "_emitted_image_id": rec["image_id"],
            "_emitted_report_hash": rec["report_hash"],
        }

    svc = OracleService(
        database_url=clean_db,
        deployment_ctx=_make_fake_ctx(),
        deployment_id=DEP_TEST,
        oracle_address=HARDHAT_ORACLE_ADDRESS,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "queue_hardening",
        ipfs_add_fn=lambda _d, name: f"bafybeiq{name[:18].replace('_', '')}",
        broadcast_fn=broadcast_fn,
        wait_receipt_fn=wait_rcpt,
        get_receipt_fn=lambda _th: None,
        get_tx_fn=lambda _th: None,
        get_audit_id_fn=lambda h: chain_audits.get(h, (0, None))[0],
        get_audit_record_fn=lambda aid: next(rec for a, rec in chain_audits.values() if a == aid),
        is_model_registered_fn=lambda _b: True,
        is_paused_fn=lambda: paused_flag["paused"],
        check_oracle_role_fn=lambda _a: True,
        image_exists_fn=lambda _i: True,
        get_pending_nonce_fn=lambda _a: 30,
        sign_tx_fn=sign_fn,
    )

    # Enqueue Job 1 (max_attempts=1) FIRST, then Job 2 SECOND.
    prep1 = svc.request_audit(
        onchain_image_id=1,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=783,
        max_attempts=1,
    )
    prep2 = svc.request_audit(
        onchain_image_id=2,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=False,
        decision_source="operator_demo",
        dataset_image_id=784,
        max_attempts=2,
    )
    # Process specifically Job 2 -> enters 'submitted' (broadcast dropped); Job 1 untouched!
    r_j2_sub = svc.process_job(prep2.job["job_id"], now=t0)
    assert r_j2_sub is not None and r_j2_sub.job_id == prep2.job["job_id"] and r_j2_sub.status == "submitted"

    # Defer Job 1 THREE times while Job 2 is in flight -> attempts stays 0, NEVER failed_permanent!
    for step in range(3):
        r_def = svc.process_job(prep1.job["job_id"], now=t0 + timedelta(seconds=10 * (step + 1)))
        assert r_def is not None and r_def.status == "prepared"
        assert "Deferring nonce allocation" in (r_def.error or "")
        with get_connection(clean_db) as conn:
            row1 = get_oracle_job(
                conn,
                job_id=prep1.job["job_id"],
                chain_id=LOCAL_CHAIN_ID,
                deployment_id=DEP_TEST,
                audit_registry_address=AUDIT_ADDR,
            )
            assert row1 is not None and row1["attempts"] == 0 and row1["status"] == "prepared"

    # Now allow Job 2 rebroadcast to succeed; process_next_job MUST prioritize submitted Job 2 over older Job 1!
    drop_broadcast_for_img.clear()
    r_prio = svc.process_next_job(now=t0 + timedelta(minutes=2))
    assert r_prio is not None
    assert r_prio.job_id == prep2.job["job_id"]
    assert r_prio.status == "confirmed"
    assert r_prio.audit_id == 12

    # Pause contract -> Job 1 transitions prepared -> blocked_paused keeping exact report_hash & report_uri!
    paused_flag["paused"] = True
    r_paused = svc.process_job(prep1.job["job_id"], now=t0 + timedelta(minutes=3))
    assert r_paused is not None and r_paused.status == "blocked_paused"
    paused_report_hash = r_paused.report_hash
    paused_report_uri = r_paused.report_uri
    assert paused_report_hash == prep1.report_hash_hex
    assert paused_report_uri is not None and paused_report_uri.startswith("ipfs://")

    # Cannot resume while contract is still paused!
    with pytest.raises(OracleServiceError, match="still paused"):
        svc.resume_paused_jobs(job_id=prep1.job["job_id"])

    # Unpause contract -> resume_paused_jobs restores Job 1 to 'prepared' with identical immutable report!
    paused_flag["paused"] = False
    resumed = svc.resume_paused_jobs(job_id=prep1.job["job_id"], now=t0 + timedelta(minutes=4))
    assert len(resumed) == 1
    assert resumed[0]["status"] == "prepared"
    assert resumed[0]["report_hash"] == paused_report_hash
    assert resumed[0]["report_uri"] == paused_report_uri

    # Enqueue Job 3, then test targeted process_job(job3_id) does NOT process Job 1 instead!
    prep3 = svc.request_audit(
        onchain_image_id=3,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=785,
    )
    r_j3 = svc.process_job(prep3.job["job_id"], now=t0 + timedelta(minutes=5))
    assert r_j3 is not None and r_j3.job_id == prep3.job["job_id"]
    assert r_j3.status == "confirmed" and r_j3.audit_id == 13

    # Finally confirm resumed Job 1 with the exact same report_hash & report_uri!
    r_j1 = svc.process_job(prep1.job["job_id"], now=t0 + timedelta(minutes=6))
    assert r_j1 is not None and r_j1.job_id == prep1.job["job_id"]
    assert r_j1.status == "confirmed" and r_j1.audit_id == 11
    assert r_j1.report_hash == paused_report_hash
    assert r_j1.report_uri == paused_report_uri


def test_regression_cli_validates_deployment_id_early_and_cold_path_containment(tmp_path: Path) -> None:
    """Checkpoint guard: CLI validates deployment_id BEFORE any filesystem/RPC work and enforces cold_path containment."""
    from oracle.service import _resolve_scoped_cold_dir, _run_cli_demo, build_cli_parser

    parser = build_cli_parser()
    # Malicious traversal deployment_id must fail immediately BEFORE touching deployment file or RPC!
    bad_args = parser.parse_args(
        [
            "--deployment-id",
            "../../evil",
            "--deployment",
            str(tmp_path / "nonexistent-manifest.json"),
        ]
    )
    with pytest.raises(OracleReportError, match="Unsafe deployment_id"):
        _run_cli_demo(bad_args)

    # Scoped cold storage helper rejects unsafe deployment_id and invalid chain_id, and enforces containment.
    cold_root = tmp_path / "cold"
    scoped = _resolve_scoped_cold_dir(cold_root, chain_id=LOCAL_CHAIN_ID, deployment_id="localhost-safe01")
    assert scoped.is_relative_to(cold_root.resolve())
    assert scoped == (cold_root / "31337" / "localhost-safe01").resolve()

    with pytest.raises(OracleReportError, match="Unsafe deployment_id"):
        _resolve_scoped_cold_dir(cold_root, chain_id=LOCAL_CHAIN_ID, deployment_id="../escape")
    with pytest.raises(OracleReportError, match="chain_id"):
        _resolve_scoped_cold_dir(cold_root, chain_id=0, deployment_id="localhost-safe01")


def test_regression_live_suite_refuses_foreign_stand_without_explicit_flag() -> None:
    """Checkpoint guard: scripts/run_lab3_07_live_suite.py fails closed if external Kubo/Hardhat is already running."""
    from scripts.run_lab3_07_live_suite import check_external_services_guard

    with pytest.raises(RuntimeError, match="Hardhat Network"):
        check_external_services_guard(
            ipfs_running=False, hardhat_running=True, allow_existing_services=False
        )
    with pytest.raises(RuntimeError, match="IPFS Kubo"):
        check_external_services_guard(
            ipfs_running=True, hardhat_running=False, allow_existing_services=False
        )
    # Clean ephemeral stand (neither running) is allowed by default:
    check_external_services_guard(
        ipfs_running=False, hardhat_running=False, allow_existing_services=False
    )
    # Explicitly consented existing stand is allowed:
    check_external_services_guard(
        ipfs_running=True, hardhat_running=True, allow_existing_services=True
    )


# ---------------------------------------------------------------------------
# 3. Live End-to-End Integration Test (Real PostgreSQL 18.7 + Kubo + Hardhat)
# ---------------------------------------------------------------------------


def _live_services_available(ipfs_url: str) -> tuple[bool, str]:
    manifest = get_manifest_path(REPO_ROOT, "localhost")
    if not manifest.is_file():
        return False, "runtime/local-deployment.json missing"
    try:
        ipfs_version(ipfs_url, timeout=2.0)
        load_deployment(manifest, REPO_ROOT, timeout=2.0, load_env_signers=False)
    except Exception as exc:
        return False, str(exc)
    return True, "ok"


def test_integration_real_oracle_end_to_end_kubo_hardhat_postgres_and_idempotency(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Full live E2E against real PostgreSQL 18.7, IPFS Kubo, and Hardhat CacheAuditRegistry
    using real AES-256-GCM encrypted image bytes and scope-isolated cold storage paths."""
    ipfs_url = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
    ok, reason = _live_services_available(ipfs_url)
    if not ok:
        pytest.skip(f"Live local Hardhat + Kubo not running ({reason})")

    manifest = get_manifest_path(REPO_ROOT, "localhost")
    ctx = load_deployment(manifest, REPO_ROOT, load_env_signers=False)
    oracle_addr = get_active_oracle(ctx)
    owner_addr = ctx.accounts["owner"]

    # Create a real synthetic PNG, encrypt with AES-256-GCM, pin to Kubo, and register on-chain.
    png_bytes = create_synthetic_png(variant=3)
    orig_hash = sha256_bytes(png_bytes)
    enc_bytes, _aes_key = encrypt_image(png_bytes)
    img_cid = ipfs_add_and_pin(enc_bytes, api_url=ipfs_url, filename="live_e2e_oracle.enc")

    img_id, _reg_tx = register_image_on_chain(
        ctx,
        owner=owner_addr,
        cid=img_cid,
        original_hash=orig_hash,
    )
    dep_id = f"live-e2e-{img_id}"
    scoped_cold_dir = tmp_path / "cold" / str(ctx.chain_id) / dep_id
    saved_cold = save_cold_copy(scoped_cold_dir, img_cid, enc_bytes)
    _seed_pg_image(
        clean_db,
        image_id=img_id,
        dataset_image_id=783,
        deployment_id=dep_id,
        registry_address=ctx.image_registry.address,
        size_bytes=len(png_bytes),
        encrypted_size_bytes=len(enc_bytes),
        cid=img_cid,
        original_hash=orig_hash.hex(),
        cold_path=str(saved_cold),
    )

    service = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=dep_id,
        oracle_address=oracle_addr,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "live_oracle",
        ipfs_api_url=ipfs_url,
    )

    # 1) First request: real LightGBM inference + IPFS pin + EIP-1559 signed tx + on-chain verify.
    prep1 = service.request_audit(
        onchain_image_id=img_id,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=783,
    )
    assert prep1.created is True

    res1 = service.process_job(prep1.job["job_id"])
    assert res1 is not None
    assert res1.job_id == prep1.job["job_id"]
    assert res1.status == "confirmed"
    assert res1.audit_id is not None and res1.audit_id >= 1
    assert res1.tx_hash is not None and res1.tx_hash.startswith("0x")
    assert res1.model_registered is True

    # Independently verify on-chain state & IPFS content!
    assert _is_model_registered(ctx, verified_forecaster.model_version_bytes32) is True
    onchain = get_audit_record(ctx, res1.audit_id)
    assert onchain["model_version"] == bytes.fromhex(EXPECTED_PRODUCTION_MODEL_SHA256)
    ipfs_bytes = ipfs_cat(str(res1.report_uri).removeprefix("ipfs://"), api_url=ipfs_url)
    ver = verify_offchain_report_against_audit(
        report_bytes=ipfs_bytes,
        input_bytes=prep1.input_bytes,
        onchain_audit=onchain,
        expected_oracle_address=oracle_addr,
        expected_report_uri=res1.report_uri,
    )
    assert ver["verified"] is True

    # 2) Idempotent repeat request with exact same logical params creates ZERO new audits!
    total_before = int(ctx.cache_audit_registry.functions.totalAudits().call())
    prep2 = service.request_audit(
        onchain_image_id=img_id,
        mode="synthetic_demo",
        forecast_date=date(2026, 10, 5),
        should_cache=True,
        decision_source="operator_demo",
        dataset_image_id=783,
    )
    assert prep2.created is False
    assert prep2.job["job_id"] == prep1.job["job_id"]
    assert prep2.job["status"] == "confirmed"
    assert prep2.job["audit_id"] == res1.audit_id
    assert service.process_next_job() is None
    assert int(ctx.cache_audit_registry.functions.totalAudits().call()) == total_before
