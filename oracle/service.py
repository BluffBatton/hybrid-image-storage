"""Request-driven real ML Oracle Service (LAB3-07).

Unites:
- Verified frozen LightGBM lgbm_11 DemandForecaster (ml/persistence.py + ml/trusted_artifacts.json)
- Hardened PostgreSQL 18 oracle_jobs queue (backend/db/)
- IPFS Kubo report pinning (backend/ipfs_client.py)
- CacheAuditRegistry publication with local EIP-1559 signing (backend/blockchain_client.py)

Reliability invariants:
- Single active worker per deployment with lease_token fencing and serialized nonce allocation.
- Immutable input/report bytes persisted and SHA-256 verified before IPFS pin and on-chain publish.
- Signed raw transaction + (tx_hash, tx_nonce) committed to PostgreSQL BEFORE RPC broadcast.
- Rebroadcasts only the exact same immutable signed transaction on crash before broadcast.
- Reconciles on-chain state (getAuditId, receipt, pending tx, AuditRecord 11-field check,
  isModelRegistered) before any new broadcast and even when attempts == max_attempts.
- Never silently converts unknown tx outcomes to confirmed or failed_permanent.
- Local-only safety guard: refuses public chains (Sepolia/Mainnet) unless explicitly permitted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import struct
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from eth_account import Account
from web3 import Web3
from web3.exceptions import TimeExhausted, TransactionNotFound
from web3.logs import DISCARD

from backend.blockchain_client import (
    DeploymentContext,
    LOCAL_CHAIN_ID,
    _compute_eip1559_fees,
    _decode_custom_error_name,
    get_active_oracle,
    get_audit_record,
    get_image_record,
    get_manifest_path,
    has_oracle_role,
    image_exists,
    load_deployment,
    load_env_file,
)
from backend.crypto_storage import (
    HEADER_AAD,
    MIN_ENCRYPTED_SIZE,
    save_cold_copy,
    sha256_bytes,
    verify_sha256,
)
from backend.db import (
    claim_next_oracle_job,
    claim_oracle_job_by_id,
    get_connection,
    get_image,
    get_ml_forecast,
    init_schema,
    insert_image,
    list_recoverable_submitted_oracle_jobs,
    mark_oracle_job_confirmed,
    mark_oracle_job_prepared,
    mark_oracle_job_submitted,
    mark_oracle_job_terminal,
    record_oracle_job_retryable_error,
    requeue_paused_oracle_jobs,
    resolve_database_url,
)
from backend.ipfs_client import DEFAULT_IPFS_API_URL, IpfsError, ipfs_add_and_pin, ipfs_cat
from ml.config import DEFAULT_ARTIFACTS_DIR, DEFAULT_TRUSTED_MANIFEST_PATH, REPO_ROOT
from ml.inference import DemandForecaster
from oracle.preparation import (
    DEFAULT_DATASET_FEATURES_CSV,
    EXPECTED_PRODUCTION_MODEL_SHA256,
    PreparedForecastJob,
    load_verified_oracle_forecaster,
    prepare_forecast_and_enqueue_job,
)
from oracle.reports import (
    ALLOWED_DECISION_SOURCES,
    OracleReportError,
    build_audit_input,
    model_sha256_to_bytes32,
    resolve_safe_artifact_path,
    validate_safe_deployment_id,
    verify_offchain_report_against_audit,
)

LOGGER = logging.getLogger("hybrid_storage.oracle")

DEFAULT_ORACLE_ARTIFACTS_DIR = REPO_ROOT / "runtime" / "oracle"
DEFAULT_LEASE_SECONDS = 300
DEFAULT_BASE_BACKOFF_SECONDS = 2
DEFAULT_MAX_BACKOFF_SECONDS = 60
DEFAULT_RECEIPT_WAIT_SECONDS = 30

# Default Hardhat local account #3 (oracle role assigned by contracts/scripts/deploy.ts).
# NEVER used on public networks; only read via ORACLE_PRIVATE_KEY env var.
ORACLE_KEY_ENV_VAR = "ORACLE_PRIVATE_KEY"


class OracleServiceError(RuntimeError):
    """Raised on fatal configuration, security, or verification failures in OracleService."""


@dataclass(frozen=True)
class SignedAuditTransaction:
    tx_hash: str
    tx_nonce: int
    signed_raw_tx_hex: str
    signer_address: str
    to_address: str
    chain_id: int


@dataclass(frozen=True)
class ProcessJobResult:
    job_id: int
    status: str
    audit_id: int | None
    tx_hash: str | None
    tx_nonce: int | None
    report_uri: str | None
    report_hash: str | None
    input_data_hash: str | None
    model_registered: bool
    reconciled_existing: bool
    error: str | None = None


def derive_deployment_id_from_manifest(manifest_path: Path) -> str:
    """Derive a path-safe deterministic deployment_id from a Hardhat deployment manifest."""
    raw = manifest_path.read_bytes()
    return derive_deployment_id(json.loads(raw.decode("utf-8")), raw)


def derive_deployment_id(parsed: Mapping[str, Any], raw: bytes) -> str:
    """Use the explicit ID or hash the exact manifest bytes, including line endings."""
    if parsed.get("deploymentId"):
        return validate_safe_deployment_id(str(parsed["deploymentId"]))
    network = str(parsed.get("network", "local")).strip().lower()
    digest = hashlib.sha256(raw).hexdigest()[:12]
    return validate_safe_deployment_id(f"{network}-{digest}")


def resolve_oracle_private_key(
    *,
    expected_oracle_address: str,
    chain_id: int,
    env: Mapping[str, str] | None = None,
    private_key: str | None = None,
) -> str:
    """Resolve and validate the dedicated oracle private key without ever logging it."""
    if chain_id != LOCAL_CHAIN_ID:
        raise OracleServiceError(
            f"LAB3-07 Oracle Service is restricted to local Hardhat (chainId={LOCAL_CHAIN_ID}); "
            f"refusing chainId={chain_id}."
        )
    env_source = os.environ if env is None else env
    raw_key = (private_key if private_key is not None else env_source.get(ORACLE_KEY_ENV_VAR, "")).strip()
    if not raw_key:
        raise OracleServiceError(
            f"Missing oracle signing key: set {ORACLE_KEY_ENV_VAR} in environment or local .env."
        )
    try:
        derived = Web3.to_checksum_address(Account.from_key(raw_key).address)
    except Exception as exc:
        raise OracleServiceError(f"Invalid private key format in {ORACLE_KEY_ENV_VAR}") from exc
    if derived.lower() != expected_oracle_address.strip().lower():
        raise OracleServiceError(
            f"Address derived from {ORACLE_KEY_ENV_VAR} ({derived}) does not match "
            f"expected oracle address ({expected_oracle_address})"
        )
    return raw_key


def build_and_verify_signed_publish_tx(
    ctx: DeploymentContext,
    *,
    oracle_address: str,
    oracle_private_key: str,
    audit_input: Mapping[str, Any],
    nonce: int,
) -> SignedAuditTransaction:
    """Build, locally sign (EIP-1559), and cryptographically verify a publishAudit transaction."""
    checksum_oracle = Web3.to_checksum_address(oracle_address)
    checksum_registry = Web3.to_checksum_address(ctx.cache_audit_registry.address)
    payload = (
        int(audit_input["imageId"]),
        bytes(audit_input["modelVersion"]),
        bytes(audit_input["inputDataHash"]),
        bytes(audit_input["reportHash"]),
        int(audit_input["periodStart"]),
        int(audit_input["periodEnd"]),
        int(audit_input["predictedRequestsScaled"]),
        bool(audit_input["shouldCache"]),
        str(audit_input["reportURI"]),
    )
    tx_fn = ctx.cache_audit_registry.functions.publishAudit(payload)
    estimated_gas = int(tx_fn.estimate_gas({"from": checksum_oracle}))
    gas_limit = (estimated_gas * 12) // 10 + 15_000
    priority_fee, max_fee = _compute_eip1559_fees(ctx.w3)

    tx = tx_fn.build_transaction(
        {
            "from": checksum_oracle,
            "value": 0,
            "nonce": int(nonce),
            "gas": gas_limit,
            "maxPriorityFeePerGas": priority_fee,
            "maxFeePerGas": max_fee,
            "chainId": int(ctx.chain_id),
            "type": 2,
        }
    )
    signed = ctx.w3.eth.account.sign_transaction(tx, private_key=oracle_private_key)
    raw_bytes = bytes(signed.raw_transaction)
    computed_hash = "0x" + Web3.keccak(raw_bytes).hex().removeprefix("0x").lower()
    signed_hash = "0x" + bytes(signed.hash).hex().removeprefix("0x").lower()
    if computed_hash != signed_hash:
        raise OracleServiceError("Signed transaction hash mismatch against keccak256(raw_transaction)")

    recovered = Web3.to_checksum_address(Account.recover_transaction(raw_bytes))
    if recovered.lower() != checksum_oracle.lower():
        raise OracleServiceError(
            f"Recovered signer ({recovered}) does not match expected oracle ({checksum_oracle})"
        )
    if int(tx["chainId"]) != int(ctx.chain_id):
        raise OracleServiceError("Signed transaction chainId mismatch")
    if int(tx["nonce"]) != int(nonce):
        raise OracleServiceError("Signed transaction nonce mismatch")
    if str(tx["to"]).lower() != checksum_registry.lower():
        raise OracleServiceError("Signed transaction destination does not match CacheAuditRegistry")

    return SignedAuditTransaction(
        tx_hash=computed_hash,
        tx_nonce=int(nonce),
        signed_raw_tx_hex="0x" + raw_bytes.hex(),
        signer_address=checksum_oracle,
        to_address=checksum_registry,
        chain_id=int(ctx.chain_id),
    )


def _verify_persisted_raw_tx_hash(tx_hash: str, signed_raw_tx_hex: str) -> bytes:
    raw_bytes = bytes.fromhex(signed_raw_tx_hex.removeprefix("0x"))
    computed = "0x" + Web3.keccak(raw_bytes).hex().removeprefix("0x").lower()
    if computed != tx_hash.lower():
        raise OracleServiceError(
            f"Persisted signed_raw_tx_hex keccak256 ({computed}) does not match tx_hash ({tx_hash})"
        )
    return raw_bytes


def _is_audit_registry_paused(ctx: DeploymentContext) -> bool:
    return bool(ctx.cache_audit_registry.functions.paused().call())


def _get_audit_id_by_report_hash(ctx: DeploymentContext, report_hash_bytes: bytes) -> int:
    return int(ctx.cache_audit_registry.functions.getAuditId(report_hash_bytes).call())


def _is_model_registered(ctx: DeploymentContext, model_version_b32: bytes) -> bool:
    return bool(ctx.cache_audit_registry.functions.isModelRegistered(model_version_b32).call())


def _normalize_hex_hash(raw: Any) -> str:
    hex_str = raw.hex() if hasattr(raw, "hex") else str(raw)
    return "0x" + hex_str.removeprefix("0x").lower()


def _signer_lock_key(chain_id: int, oracle_address: str) -> int:
    digest = hashlib.sha256(
        f"oracle_signer_nonce:{int(chain_id)}:{oracle_address.strip().lower()}".encode("utf-8")
    ).digest()
    return int(struct.unpack(">q", digest[:8])[0])


def _extract_verified_audit_from_receipt(
    ctx: DeploymentContext,
    receipt: Mapping[str, Any],
    *,
    expected_tx_hash: str,
    expected_audit_registry: str,
    expected_image_id: int | None = None,
    expected_report_hash: bytes | None = None,
    expected_audit_id: int | None = None,
) -> int:
    """Verify receipt status, tx_hash, contract address, and AuditPublished event fields."""
    if int(receipt.get("status", 0)) != 1:
        raise OracleServiceError(f"Receipt for tx {expected_tx_hash} is not successful (status!=1)")

    rcpt_tx = receipt.get("transactionHash")
    if rcpt_tx is not None and _normalize_hex_hash(rcpt_tx) != expected_tx_hash.lower():
        raise OracleServiceError(
            f"Receipt transactionHash ({_normalize_hex_hash(rcpt_tx)}) != expected ({expected_tx_hash})"
        )

    rcpt_to = receipt.get("to")
    if rcpt_to is not None and str(rcpt_to).lower() != expected_audit_registry.lower():
        raise OracleServiceError(
            f"Receipt destination ({rcpt_to}) != CacheAuditRegistry ({expected_audit_registry})"
        )

    events = ctx.cache_audit_registry.events.AuditPublished().process_receipt(receipt, errors=DISCARD)
    if not events:
        raise OracleServiceError("AuditPublished event missing from confirmed receipt")

    for ev in events:
        ev_addr = ev.get("address")
        if ev_addr is not None and str(ev_addr).lower() != expected_audit_registry.lower():
            continue
        ev_tx = ev.get("transactionHash")
        if ev_tx is not None and _normalize_hex_hash(ev_tx) != expected_tx_hash.lower():
            continue
        args = ev["args"]
        aid = int(args["auditId"])
        if expected_audit_id is not None and aid != int(expected_audit_id):
            continue
        if expected_image_id is not None and "imageId" in args and int(args["imageId"]) != int(expected_image_id):
            continue
        if expected_report_hash is not None and "reportHash" in args and bytes(args["reportHash"]) != expected_report_hash:
            continue
        return aid

    raise OracleServiceError(
        f"No matching AuditPublished event from {expected_audit_registry} in receipt for tx {expected_tx_hash}"
    )


def _find_tx_hash_for_audit_id(
    ctx: DeploymentContext,
    audit_id: int,
    *,
    expected_audit_registry: str | None = None,
    expected_report_hash: bytes | None = None,
) -> str | None:
    """Query AuditPublished event logs for audit_id; lets RPC errors propagate for retry."""
    registry_addr = (expected_audit_registry or ctx.cache_audit_registry.address).lower()
    logs = ctx.cache_audit_registry.events.AuditPublished().get_logs(
        from_block=0,
        argument_filters={"auditId": int(audit_id)},
    )
    for log in logs:
        log_addr = log.get("address")
        if log_addr is not None and str(log_addr).lower() != registry_addr:
            continue
        args = log.get("args", {})
        if int(args.get("auditId", -1)) != int(audit_id):
            continue
        if expected_report_hash is not None and "reportHash" in args and bytes(args["reportHash"]) != expected_report_hash:
            continue
        return _normalize_hex_hash(log["transactionHash"])
    return None


def _backoff_seconds(attempts: int, base: int = DEFAULT_BASE_BACKOFF_SECONDS, cap: int = DEFAULT_MAX_BACKOFF_SECONDS) -> int:
    return min(cap, base * (2 ** max(0, attempts)))


class OracleService:
    """Single-worker request-driven ML Oracle Service for one deployment scope."""

    def __init__(
        self,
        *,
        database_url: str,
        deployment_ctx: DeploymentContext,
        deployment_id: str,
        oracle_address: str,
        oracle_private_key: str,
        forecaster: DemandForecaster,
        worker_id: str = "oracle-worker-1",
        oracle_artifacts_dir: Path = DEFAULT_ORACLE_ARTIFACTS_DIR,
        ipfs_api_url: str = DEFAULT_IPFS_API_URL,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        receipt_wait_seconds: int = DEFAULT_RECEIPT_WAIT_SECONDS,
        base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
        ipfs_add_fn: Callable[[bytes, str], str] | None = None,
        broadcast_fn: Callable[[bytes], str] | None = None,
        wait_receipt_fn: Callable[[str, int], Mapping[str, Any]] | None = None,
        get_receipt_fn: Callable[[str], Mapping[str, Any] | None] | None = None,
        get_tx_fn: Callable[[str], Mapping[str, Any] | None] | None = None,
        get_audit_id_fn: Callable[[bytes], int] | None = None,
        find_audit_tx_fn: Callable[[int], str | None] | None = None,
        get_audit_record_fn: Callable[[int], Mapping[str, Any]] | None = None,
        is_model_registered_fn: Callable[[bytes], bool] | None = None,
        is_paused_fn: Callable[[], bool] | None = None,
        check_oracle_role_fn: Callable[[str], bool] | None = None,
        image_exists_fn: Callable[[int], bool] | None = None,
        get_pending_nonce_fn: Callable[[str], int] | None = None,
        sign_tx_fn: Callable[[Mapping[str, Any], int], SignedAuditTransaction] | None = None,
        artifact_writer_fn: Callable[..., tuple[Path, Path]] | None = None,
    ) -> None:
        if int(deployment_ctx.chain_id) != LOCAL_CHAIN_ID:
            raise OracleServiceError(
                f"LAB3-07 OracleService refuses non-local chainId={deployment_ctx.chain_id}; "
                f"expected Hardhat localhost ({LOCAL_CHAIN_ID})."
            )
        self.database_url = resolve_database_url(database_url)
        self.ctx = deployment_ctx
        self.chain_id = int(deployment_ctx.chain_id)
        self.deployment_id = validate_safe_deployment_id(deployment_id)
        self.image_registry_address = Web3.to_checksum_address(deployment_ctx.image_registry.address)
        self.audit_registry_address = Web3.to_checksum_address(deployment_ctx.cache_audit_registry.address)
        self.oracle_address = Web3.to_checksum_address(oracle_address)
        # Validate private key matches oracle_address without ever storing in repr/logs.
        self._oracle_private_key = resolve_oracle_private_key(
            expected_oracle_address=self.oracle_address,
            chain_id=self.chain_id,
            private_key=oracle_private_key,
        )
        if not isinstance(forecaster, DemandForecaster):
            raise OracleServiceError(
                f"forecaster must be a verified DemandForecaster instance, got {type(forecaster).__name__}"
            )
        if forecaster.model_sha256.lower() != EXPECTED_PRODUCTION_MODEL_SHA256.lower():
            raise OracleServiceError(
                f"Forecaster model SHA-256 ({forecaster.model_sha256}) does not match "
                f"expected production model ({EXPECTED_PRODUCTION_MODEL_SHA256})"
            )
        self.forecaster = forecaster
        self.worker_id = worker_id.strip()
        self.oracle_artifacts_dir = Path(oracle_artifacts_dir)
        self.ipfs_api_url = ipfs_api_url
        self.lease_seconds = int(lease_seconds)
        self.receipt_wait_seconds = int(receipt_wait_seconds)
        self.base_backoff_seconds = int(base_backoff_seconds)
        self._nonce_lock = threading.Lock()
        self._artifact_writer = artifact_writer_fn

        # Injectable transport hooks (default to real Kubo + web3.py helpers).
        self._ipfs_add = ipfs_add_fn or self._default_ipfs_add
        self._broadcast = broadcast_fn or self._default_broadcast
        self._wait_receipt = wait_receipt_fn or self._default_wait_receipt
        self._get_receipt = get_receipt_fn or self._default_get_receipt
        self._get_tx = get_tx_fn or self._default_get_tx
        self._get_audit_id = get_audit_id_fn or (lambda h: _get_audit_id_by_report_hash(self.ctx, h))
        self._find_audit_tx = find_audit_tx_fn or (
            lambda aid: _find_tx_hash_for_audit_id(
                self.ctx, aid, expected_audit_registry=self.audit_registry_address
            )
        )
        self._get_audit_record = get_audit_record_fn or (lambda aid: get_audit_record(self.ctx, aid))
        self._is_model_registered = is_model_registered_fn or (lambda b32: _is_model_registered(self.ctx, b32))
        self._is_paused = is_paused_fn or (lambda: _is_audit_registry_paused(self.ctx))
        self._check_oracle_role = check_oracle_role_fn or self._default_check_oracle_role
        self._image_exists = image_exists_fn or (lambda img_id: image_exists(self.ctx, img_id))
        self._get_pending_nonce = get_pending_nonce_fn or (
            lambda addr: int(self.ctx.w3.eth.get_transaction_count(Web3.to_checksum_address(addr), "pending"))
        )
        self._sign_tx = sign_tx_fn or self._default_sign_tx

    @contextmanager
    def _signer_advisory_lock(self) -> Iterator[None]:
        """Cross-instance & cross-process PostgreSQL session advisory lock per (chain_id, oracle_address)."""
        lock_id = _signer_lock_key(self.chain_id, self.oracle_address)
        with self._nonce_lock:
            with get_connection(self.database_url) as lock_conn:
                with lock_conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_lock(%s)", (lock_id,))
                lock_conn.commit()
                try:
                    yield
                finally:
                    try:
                        with lock_conn.cursor() as cur:
                            cur.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
                        lock_conn.commit()
                    except Exception:
                        pass

    def _default_ipfs_add(self, data: bytes, filename: str) -> str:
        return ipfs_add_and_pin(data, api_url=self.ipfs_api_url, filename=filename)

    def _default_broadcast(self, raw_tx_bytes: bytes) -> str:
        tx_hash_bytes = self.ctx.w3.eth.send_raw_transaction(raw_tx_bytes)
        hex_str = tx_hash_bytes.hex() if hasattr(tx_hash_bytes, "hex") else str(tx_hash_bytes)
        return "0x" + hex_str.removeprefix("0x").lower()

    def _default_wait_receipt(self, tx_hash: str, timeout: int) -> Mapping[str, Any]:
        return self.ctx.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)

    def _default_get_receipt(self, tx_hash: str) -> Mapping[str, Any] | None:
        try:
            return self.ctx.w3.eth.get_transaction_receipt(tx_hash)
        except TransactionNotFound:
            return None

    def _default_get_tx(self, tx_hash: str) -> Mapping[str, Any] | None:
        try:
            return self.ctx.w3.eth.get_transaction(tx_hash)
        except TransactionNotFound:
            return None

    def _default_check_oracle_role(self, addr: str) -> bool:
        active = get_active_oracle(self.ctx)
        return active.lower() == addr.lower() and has_oracle_role(self.ctx, addr)

    def _default_sign_tx(self, audit_input: Mapping[str, Any], nonce: int) -> SignedAuditTransaction:
        return build_and_verify_signed_publish_tx(
            self.ctx,
            oracle_address=self.oracle_address,
            oracle_private_key=self._oracle_private_key,
            audit_input=audit_input,
            nonce=nonce,
        )

    def request_audit(
        self,
        *,
        onchain_image_id: int,
        mode: str,
        forecast_date: date,
        should_cache: bool,
        decision_source: str,
        dataset_image_id: int | None = None,
        now: datetime | None = None,
        max_attempts: int = 5,
        features_csv_path: Path = DEFAULT_DATASET_FEATURES_CSV,
        require_val_select_for_demo: bool = True,
        existing_forecast_id: int | None = None,
        existing_forecast_stratum: str | None = None,
        existing_history_metadata: Mapping[str, Any] | None = None,
    ) -> PreparedForecastJob:
        """Atomically persist canonical artifacts and idempotently enqueue oracle_jobs row.

        Immutable input/report files are written atomically BEFORE PostgreSQL COMMIT so no
        claimable job can ever exist without its exact canonical bytes on disk.
        """
        with get_connection(self.database_url) as conn:
            return prepare_forecast_and_enqueue_job(
                conn,
                forecaster=self.forecaster,
                chain_id=self.chain_id,
                deployment_id=self.deployment_id,
                image_registry_address=self.image_registry_address,
                audit_registry_address=self.audit_registry_address,
                onchain_image_id=onchain_image_id,
                mode=mode,
                forecast_date=forecast_date,
                should_cache=should_cache,
                decision_source=decision_source,
                dataset_image_id=dataset_image_id,
                now=now,
                max_attempts=max_attempts,
                features_csv_path=features_csv_path,
                require_val_select_for_demo=require_val_select_for_demo,
                oracle_artifacts_dir=self.oracle_artifacts_dir,
                artifact_writer_fn=self._artifact_writer,
                existing_forecast_id=existing_forecast_id,
                existing_forecast_stratum=existing_forecast_stratum,
                existing_history_metadata=existing_history_metadata,
            )

    def _load_verified_immutable_artifacts(
        self,
        job: Mapping[str, Any],
    ) -> tuple[Path, bytes, Path, bytes, str]:
        """Load and strictly verify immutable on-disk input/report JSON bytes (no reconstruction)."""
        idem_key = str(job["idempotency_key"])
        stem = idem_key[:24]
        in_path = resolve_safe_artifact_path(
            self.oracle_artifacts_dir,
            stored_path=job.get("input_path"),
            chain_id=self.chain_id,
            deployment_id=self.deployment_id,
            default_filename=f"input_{stem}.json",
            repo_root=REPO_ROOT,
        )
        rep_path = resolve_safe_artifact_path(
            self.oracle_artifacts_dir,
            stored_path=job.get("report_path"),
            chain_id=self.chain_id,
            deployment_id=self.deployment_id,
            default_filename=f"report_{stem}.json",
            repo_root=REPO_ROOT,
        )
        if not in_path.is_file() or not rep_path.is_file():
            raise OracleReportError(
                f"Immutable oracle artifacts missing on disk for job #{job['job_id']} "
                f"({in_path.name}, {rep_path.name}); refusing approximate reconstruction"
            )

        in_bytes = in_path.read_bytes()
        rep_bytes = rep_path.read_bytes()
        expected_in_hash = str(job["input_data_hash"])
        if not verify_sha256(in_bytes, bytes.fromhex(expected_in_hash)):
            raise OracleReportError("On-disk input JSON SHA-256 does not match oracle_jobs.input_data_hash")

        rep_hash_hex = sha256_bytes(rep_bytes).hex()
        expected_rep_hash = job.get("report_hash")
        if expected_rep_hash is None:
            raise OracleReportError(
                f"Oracle job #{job['job_id']} is missing pre-committed report_hash; refusing unverified report"
            )
        if not verify_sha256(rep_bytes, bytes.fromhex(str(expected_rep_hash))):
            raise OracleReportError("On-disk report JSON SHA-256 does not match oracle_jobs.report_hash")

        report_obj = json.loads(rep_bytes.decode("utf-8"))
        if str(report_obj.get("inputDataHash", "")).lower() != f"0x{expected_in_hash}".lower():
            raise OracleReportError("On-disk report JSON inputDataHash disagrees with oracle_jobs.input_data_hash")
        if str(report_obj.get("model", {}).get("modelSha256", "")).lower() != str(job["model_sha256"]).lower():
            raise OracleReportError("On-disk report JSON modelSha256 disagrees with oracle_jobs.model_sha256")
        decision = report_obj.get("cachingDecision")
        if (
            not isinstance(decision, dict)
            or not isinstance(decision.get("shouldCache"), bool)
            or decision.get("decisionSource") not in ALLOWED_DECISION_SOURCES
        ):
            raise OracleReportError("On-disk report JSON contains invalid cachingDecision")

        return in_path, in_bytes, rep_path, rep_bytes, rep_hash_hex

    def _confirm_against_onchain_audit(
        self,
        *,
        job: Mapping[str, Any],
        lease_token: str,
        audit_id: int,
        tx_hash: str,
        input_bytes: bytes,
        report_bytes: bytes,
        report_uri: str,
        reconciled_existing: bool = False,
        now: datetime,
    ) -> ProcessJobResult:
        """Read AuditRecord + isModelRegistered from chain, verify all fields, and mark confirmed.

        Transient RPC failures keep the job claimable for reconciliation instead of stranding its lease.
        """
        try:
            onchain_rec = self._get_audit_record(audit_id)
        except Exception as exc:
            LOGGER.warning("Transient RPC error reading getAudit(%s) for job %s: %s", audit_id, job["job_id"], exc)
            return self._schedule_retry(
                job=job,
                lease_token=lease_token,
                error_message=f"RPC getAudit({audit_id}) error: {exc}",
                now=now,
            )

        verify_offchain_report_against_audit(
            report_bytes=report_bytes,
            input_bytes=input_bytes,
            onchain_audit=onchain_rec,
            expected_oracle_address=self.oracle_address,
            expected_report_uri=report_uri,
        )

        model_b32 = model_sha256_to_bytes32(str(job["model_sha256"]))
        try:
            model_ok = bool(self._is_model_registered(model_b32))
        except Exception as exc:
            LOGGER.warning("Transient RPC error checking isModelRegistered for job %s: %s", job["job_id"], exc)
            return self._schedule_retry(
                job=job,
                lease_token=lease_token,
                error_message=f"RPC isModelRegistered error: {exc}",
                now=now,
            )
        if not model_ok:
            raise OracleServiceError(
                f"CacheAuditRegistry.isModelRegistered returned False after audit #{audit_id}"
            )

        with get_connection(self.database_url) as conn:
            confirmed = mark_oracle_job_confirmed(
                conn,
                job_id=int(job["job_id"]),
                chain_id=self.chain_id,
                deployment_id=self.deployment_id,
                audit_registry_address=self.audit_registry_address,
                worker_id=self.worker_id,
                lease_token=lease_token,
                audit_id=audit_id,
                tx_hash=tx_hash,
                now=now,
            )

        return ProcessJobResult(
            job_id=int(confirmed["job_id"]),
            status="confirmed",
            audit_id=int(confirmed["audit_id"]),
            tx_hash=str(confirmed["tx_hash"]),
            tx_nonce=confirmed["tx_nonce"],
            report_uri=str(confirmed["report_uri"]),
            report_hash=str(confirmed["report_hash"]),
            input_data_hash=str(confirmed["input_data_hash"]),
            model_registered=True,
            reconciled_existing=reconciled_existing,
        )

    def _schedule_retry(
        self,
        *,
        job: Mapping[str, Any],
        lease_token: str,
        error_message: str,
        consume_attempt: bool = True,
        now: datetime,
    ) -> ProcessJobResult:
        delay = _backoff_seconds(int(job["attempts"]), base=self.base_backoff_seconds)
        next_retry = now + timedelta(seconds=delay)
        with get_connection(self.database_url) as conn:
            updated = record_oracle_job_retryable_error(
                conn,
                job_id=int(job["job_id"]),
                chain_id=self.chain_id,
                deployment_id=self.deployment_id,
                audit_registry_address=self.audit_registry_address,
                worker_id=self.worker_id,
                lease_token=lease_token,
                error_message=error_message[:1000],
                next_retry_at=next_retry,
                consume_attempt=consume_attempt,
                now=now,
            )
        return ProcessJobResult(
            job_id=int(updated["job_id"]),
            status=str(updated["status"]),
            audit_id=updated["audit_id"],
            tx_hash=updated["tx_hash"],
            tx_nonce=updated["tx_nonce"],
            report_uri=updated["report_uri"],
            report_hash=updated["report_hash"],
            input_data_hash=str(updated["input_data_hash"]),
            model_registered=False,
            reconciled_existing=False,
            error=str(updated["last_error"]),
        )

    def _defer_without_consuming_attempt(
        self,
        *,
        job: Mapping[str, Any],
        lease_token: str,
        reason: str,
        now: datetime,
    ) -> ProcessJobResult:
        """Release lease and reschedule without incrementing attempts (used when waiting for nonce)."""
        return self._schedule_retry(
            job=job,
            lease_token=lease_token,
            error_message=reason,
            consume_attempt=False,
            now=now,
        )

    def resume_paused_jobs(
        self,
        *,
        job_id: int | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Requeue blocked_paused jobs once CacheAuditRegistry is unpaused, preserving immutable artifacts."""
        if self._is_paused():
            raise OracleServiceError("CacheAuditRegistry is still paused; refusing to resume blocked_paused jobs")
        ts = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        with get_connection(self.database_url) as conn:
            return requeue_paused_oracle_jobs(
                conn,
                chain_id=self.chain_id,
                deployment_id=self.deployment_id,
                audit_registry_address=self.audit_registry_address,
                job_id=job_id,
                now=ts,
            )

    def _mark_terminal(
        self,
        *,
        job: Mapping[str, Any],
        lease_token: str,
        status: str,
        error_message: str,
        tx_outcome_confirmed_reverted: bool = False,
        now: datetime,
    ) -> ProcessJobResult:
        with get_connection(self.database_url) as conn:
            updated = mark_oracle_job_terminal(
                conn,
                job_id=int(job["job_id"]),
                chain_id=self.chain_id,
                deployment_id=self.deployment_id,
                audit_registry_address=self.audit_registry_address,
                worker_id=self.worker_id,
                lease_token=lease_token,
                status=status,
                error_message=error_message[:1000],
                tx_outcome_confirmed_reverted=tx_outcome_confirmed_reverted,
                now=now,
            )
        return ProcessJobResult(
            job_id=int(updated["job_id"]),
            status=str(updated["status"]),
            audit_id=updated["audit_id"],
            tx_hash=updated["tx_hash"],
            tx_nonce=updated["tx_nonce"],
            report_uri=updated["report_uri"],
            report_hash=updated["report_hash"],
            input_data_hash=str(updated["input_data_hash"]),
            model_registered=False,
            reconciled_existing=False,
            error=str(updated["last_error"]),
        )

    def process_next_job(
        self,
        *,
        now: datetime | None = None,
    ) -> ProcessJobResult | None:
        """Claim and process at most one eligible job from PostgreSQL oracle_jobs (submitted first)."""
        ts = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        with get_connection(self.database_url) as conn:
            job = claim_next_oracle_job(
                conn,
                chain_id=self.chain_id,
                deployment_id=self.deployment_id,
                audit_registry_address=self.audit_registry_address,
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
                now=ts,
            )
        if job is None:
            return None
        return self._process_claimed_job(job, now=ts)

    def process_job(
        self,
        job_id: int,
        *,
        now: datetime | None = None,
    ) -> ProcessJobResult | None:
        """Claim and process one specific eligible job by job_id (never returns a different job)."""
        ts = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
        with get_connection(self.database_url) as conn:
            job = claim_oracle_job_by_id(
                conn,
                job_id=int(job_id),
                chain_id=self.chain_id,
                deployment_id=self.deployment_id,
                audit_registry_address=self.audit_registry_address,
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
                now=ts,
            )
        if job is None:
            return None
        return self._process_claimed_job(job, now=ts)

    def _process_claimed_job(
        self,
        job: dict[str, Any],
        *,
        now: datetime,
    ) -> ProcessJobResult:
        lease_token = str(job["lease_token"])
        with get_connection(self.database_url) as conn:
            forecast = get_ml_forecast(
                conn,
                forecast_id=int(job["forecast_id"]),
                chain_id=self.chain_id,
                deployment_id=self.deployment_id,
                registry_address=self.image_registry_address,
            )
        if forecast is None:
            return self._mark_terminal(
                job=job,
                lease_token=lease_token,
                status="failed_permanent",
                error_message=f"Linked ml_forecasts row {job['forecast_id']} not found",
                now=now,
            )

        # Strictly load & SHA-256 verify immutable input & report bytes (never approximate).
        try:
            in_path, in_bytes, rep_path, rep_bytes, rep_hash_hex = self._load_verified_immutable_artifacts(job)
        except Exception as exc:
            if job["status"] == "submitted":
                return self._schedule_retry(
                    job=job, lease_token=lease_token, error_message=f"Artifact check error: {exc}", now=now
                )
            return self._mark_terminal(
                job=job,
                lease_token=lease_token,
                status="failed_permanent",
                error_message=f"Artifact integrity failure: {exc}",
                now=now,
            )

        # Stage 1: pending -> prepared (pin immutable report in IPFS and commit metadata).
        if job["status"] == "pending":
            try:
                cid = self._ipfs_add(rep_bytes, rep_path.name)
                report_uri = f"ipfs://{cid}"
                if len(report_uri.encode("utf-8")) > 256:
                    raise OracleReportError("report_uri exceeds 256 UTF-8 bytes")
            except IpfsError as exc:
                LOGGER.warning("Transient IPFS failure for job %s: %s", job["job_id"], exc)
                return self._schedule_retry(
                    job=job, lease_token=lease_token, error_message=f"IPFS error: {exc}", now=now
                )
            except Exception as exc:
                return self._mark_terminal(
                    job=job,
                    lease_token=lease_token,
                    status="failed_permanent",
                    error_message=f"Invalid IPFS report URI: {exc}",
                    now=now,
                )

            with get_connection(self.database_url) as conn:
                job = mark_oracle_job_prepared(
                    conn,
                    job_id=int(job["job_id"]),
                    chain_id=self.chain_id,
                    deployment_id=self.deployment_id,
                    audit_registry_address=self.audit_registry_address,
                    worker_id=self.worker_id,
                    lease_token=lease_token,
                    report_hash=rep_hash_hex,
                    input_path=str(in_path.relative_to(REPO_ROOT).as_posix())
                    if in_path.resolve().is_relative_to(REPO_ROOT.resolve())
                    else str(in_path),
                    report_path=str(rep_path.relative_to(REPO_ROOT).as_posix())
                    if rep_path.resolve().is_relative_to(REPO_ROOT.resolve())
                    else str(rep_path),
                    report_uri=report_uri,
                    now=now,
                )

        report_hash_bytes = bytes.fromhex(str(job["report_hash"]))
        report_uri = str(job["report_uri"])

        # Stage 2: Always reconcile on-chain state BEFORE any new signing/broadcast!
        try:
            existing_audit_id = self._get_audit_id(report_hash_bytes)
        except Exception as exc:
            LOGGER.warning("Transient RPC error checking getAuditId for job %s: %s", job["job_id"], exc)
            return self._schedule_retry(
                job=job, lease_token=lease_token, error_message=f"RPC getAuditId error: {exc}", now=now
            )

        if existing_audit_id > 0:
            # NEVER blindly trust job["tx_hash"]! Verify the ACTUAL AuditPublished event & receipt!
            try:
                actual_tx_hash = self._find_audit_tx(existing_audit_id)
            except Exception as exc:
                LOGGER.warning("Transient RPC error querying AuditPublished logs for audit #%s: %s", existing_audit_id, exc)
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message=f"RPC AuditPublished log lookup error for audit #{existing_audit_id}: {exc}",
                    now=now,
                )
            if not actual_tx_hash:
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message=f"Audit #{existing_audit_id} exists on-chain but AuditPublished tx log not yet indexed",
                    now=now,
                )

            try:
                actual_receipt = self._get_receipt(actual_tx_hash)
            except Exception as exc:
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message=f"RPC get_receipt error for audit #{existing_audit_id} tx {actual_tx_hash}: {exc}",
                    now=now,
                )
            if actual_receipt is None:
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message=f"Receipt not yet available for AuditPublished tx {actual_tx_hash}",
                    now=now,
                )

            _extract_verified_audit_from_receipt(
                self.ctx,
                actual_receipt,
                expected_tx_hash=actual_tx_hash,
                expected_audit_registry=self.audit_registry_address,
                expected_image_id=int(job["image_id"]),
                expected_report_hash=report_hash_bytes,
                expected_audit_id=existing_audit_id,
            )

            if job["status"] == "submitted":
                persisted_tx_hash = str(job["tx_hash"])
                if job.get("signed_raw_tx_hex"):
                    _verify_persisted_raw_tx_hash(persisted_tx_hash, str(job["signed_raw_tx_hex"]))
                if actual_tx_hash.lower() != persisted_tx_hash.lower():
                    # Persisted submitted tx_hash did NOT create existing_audit_id!
                    try:
                        submitted_receipt = self._get_receipt(persisted_tx_hash)
                    except Exception as exc:
                        return self._schedule_retry(
                            job=job,
                            lease_token=lease_token,
                            error_message=(
                                f"Audit #{existing_audit_id} published by {actual_tx_hash} != persisted {persisted_tx_hash}; "
                                f"RPC error inspecting persisted tx receipt: {exc}"
                            ),
                            now=now,
                        )
                    if submitted_receipt is not None and int(submitted_receipt.get("status", 0)) == 0:
                        return self._mark_terminal(
                            job=job,
                            lease_token=lease_token,
                            status="failed_permanent",
                            error_message=(
                                f"Persisted submitted tx {persisted_tx_hash} reverted on-chain; "
                                f"audit #{existing_audit_id} was published by different tx {actual_tx_hash}"
                            ),
                            tx_outcome_confirmed_reverted=True,
                            now=now,
                        )
                    return self._schedule_retry(
                        job=job,
                        lease_token=lease_token,
                        error_message=(
                            f"Tx hash mismatch: persisted submitted tx_hash ({persisted_tx_hash}) does not match "
                            f"actual AuditPublished tx ({actual_tx_hash}) for audit #{existing_audit_id}; "
                            "refusing to confirm with unverified tx_hash"
                        ),
                        now=now,
                    )
                confirmed_tx_hash = persisted_tx_hash
            else:
                confirmed_tx_hash = actual_tx_hash

            return self._confirm_against_onchain_audit(
                job=job,
                lease_token=lease_token,
                audit_id=existing_audit_id,
                tx_hash=confirmed_tx_hash,
                input_bytes=in_bytes,
                report_bytes=rep_bytes,
                report_uri=report_uri,
                reconciled_existing=True,
                now=now,
            )

        # Stage 3: Reconcile an already-submitted transaction (never allocate a new nonce!).
        if job["status"] == "submitted":
            tx_hash = str(job["tx_hash"])
            if not job.get("signed_raw_tx_hex"):
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message="Submitted job lacks signed_raw_tx_hex; awaiting manual reconciliation",
                    now=now,
                )
            raw_tx_bytes = _verify_persisted_raw_tx_hash(tx_hash, str(job["signed_raw_tx_hex"]))

            try:
                receipt = self._get_receipt(tx_hash)
            except Exception as exc:
                return self._schedule_retry(
                    job=job, lease_token=lease_token, error_message=f"RPC get_receipt error: {exc}", now=now
                )

            if receipt is not None:
                if int(receipt["status"]) == 1:
                    audit_id = _extract_verified_audit_from_receipt(
                        self.ctx,
                        receipt,
                        expected_tx_hash=tx_hash,
                        expected_audit_registry=self.audit_registry_address,
                        expected_image_id=int(job["image_id"]),
                        expected_report_hash=report_hash_bytes,
                    )
                    try:
                        chain_audit_id = self._get_audit_id(report_hash_bytes)
                    except Exception as exc:
                        return self._schedule_retry(
                            job=job,
                            lease_token=lease_token,
                            error_message=f"RPC getAuditId verification error after receipt: {exc}",
                            now=now,
                        )
                    if chain_audit_id != audit_id:
                        raise OracleServiceError(
                            f"Receipt auditId {audit_id} disagrees with CacheAuditRegistry.getAuditId(reportHash)"
                        )
                    return self._confirm_against_onchain_audit(
                        job=job,
                        lease_token=lease_token,
                        audit_id=audit_id,
                        tx_hash=tx_hash,
                        input_bytes=in_bytes,
                        report_bytes=rep_bytes,
                        report_uri=report_uri,
                        now=now,
                    )
                return self._mark_terminal(
                    job=job,
                    lease_token=lease_token,
                    status="failed_permanent",
                    error_message=f"Submitted tx {tx_hash} reverted on-chain (receipt.status=0)",
                    tx_outcome_confirmed_reverted=True,
                    now=now,
                )

            # No receipt yet: check if tx is already pending in mempool.
            try:
                pending_tx = self._get_tx(tx_hash)
            except Exception as exc:
                return self._schedule_retry(
                    job=job, lease_token=lease_token, error_message=f"RPC get_tx error: {exc}", now=now
                )

            if pending_tx is not None:
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message=f"Submitted tx {tx_hash} still pending in mempool",
                    now=now,
                )

            # Crash window recovery: DB committed signed_raw_tx_hex before broadcast reached node.
            # Rebroadcast the EXACT SAME immutable signed transaction (never a new nonce!).
            try:
                if self._is_paused():
                    # Keep status='submitted' so job is never lost on pause!
                    return self._schedule_retry(
                        job=job,
                        lease_token=lease_token,
                        error_message="CacheAuditRegistry is paused; deferring rebroadcast of submitted tx",
                        now=now,
                    )
                sent_hash = self._broadcast(raw_tx_bytes)
                if sent_hash.lower() != tx_hash.lower():
                    raise OracleServiceError(
                        f"Broadcast returned tx_hash {sent_hash} != persisted {tx_hash}"
                    )
                receipt = self._wait_receipt(tx_hash, self.receipt_wait_seconds)
            except Exception as exc:
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message=f"RPC rebroadcast/receipt error (outcome unknown): {exc}",
                    now=now,
                )

            if int(receipt["status"]) != 1:
                return self._mark_terminal(
                    job=job,
                    lease_token=lease_token,
                    status="failed_permanent",
                    error_message=f"Rebroadcast tx {tx_hash} reverted on-chain (receipt.status=0)",
                    tx_outcome_confirmed_reverted=True,
                    now=now,
                )
            audit_id = _extract_verified_audit_from_receipt(
                self.ctx,
                receipt,
                expected_tx_hash=tx_hash,
                expected_audit_registry=self.audit_registry_address,
                expected_image_id=int(job["image_id"]),
                expected_report_hash=report_hash_bytes,
            )
            try:
                chain_audit_id = self._get_audit_id(report_hash_bytes)
            except Exception as exc:
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message=f"RPC getAuditId verification error after rebroadcast: {exc}",
                    now=now,
                )
            if chain_audit_id != audit_id:
                raise OracleServiceError(
                    f"Rebroadcast receipt auditId {audit_id} disagrees with getAuditId(reportHash)"
                )
            return self._confirm_against_onchain_audit(
                job=job,
                lease_token=lease_token,
                audit_id=audit_id,
                tx_hash=tx_hash,
                input_bytes=in_bytes,
                report_bytes=rep_bytes,
                report_uri=report_uri,
                now=now,
            )

        # Stage 4: prepared -> cross-process advisory lock -> sign locally -> COMMIT submitted -> broadcast.
        with self._signer_advisory_lock():
            with get_connection(self.database_url) as conn:
                in_flight = [
                    j
                    for j in list_recoverable_submitted_oracle_jobs(
                        conn,
                        chain_id=self.chain_id,
                        deployment_id=self.deployment_id,
                        audit_registry_address=self.audit_registry_address,
                    )
                    if int(j["job_id"]) != int(job["job_id"])
                ]
            if in_flight:
                # Waiting for another submitted tx MUST NOT consume attempts or trigger failed_permanent!
                return self._defer_without_consuming_attempt(
                    job=job,
                    lease_token=lease_token,
                    reason=(
                        f"Deferring nonce allocation while job {in_flight[0]['job_id']} "
                        "has an unconfirmed submitted tx in flight"
                    ),
                    now=now,
                )

            # Check on-chain preconditions distinctly (pause vs missing ORACLE_ROLE vs missing image).
            try:
                if self._is_paused():
                    return self._mark_terminal(
                        job=job,
                        lease_token=lease_token,
                        status="blocked_paused",
                        error_message="CacheAuditRegistry is paused",
                        now=now,
                    )
                if not self._check_oracle_role(self.oracle_address):
                    return self._mark_terminal(
                        job=job,
                        lease_token=lease_token,
                        status="failed_permanent",
                        error_message=f"Oracle account {self.oracle_address} is not active ORACLE_ROLE",
                        now=now,
                    )
                if not self._image_exists(int(job["image_id"])):
                    return self._mark_terminal(
                        job=job,
                        lease_token=lease_token,
                        status="failed_permanent",
                        error_message=f"Image {job['image_id']} does not exist in ImageRegistry",
                        now=now,
                    )
            except Exception as exc:
                return self._schedule_retry(
                    job=job, lease_token=lease_token, error_message=f"RPC pre-check error: {exc}", now=now
                )

            report_obj = json.loads(rep_bytes.decode("utf-8"))
            audit_input = build_audit_input(
                image_id=int(job["image_id"]),
                model_sha256=str(job["model_sha256"]),
                input_data_hash_hex=str(job["input_data_hash"]),
                report_hash_hex=str(job["report_hash"]),
                period_start=int(report_obj["periodStart"]),
                period_end=int(report_obj["periodEnd"]),
                predicted_requests_scaled=int(report_obj["prediction"]["predictedRequestsScaled"]),
                should_cache=bool(report_obj["cachingDecision"]["shouldCache"]),
                report_uri=report_uri,
            )

            try:
                tx_nonce = int(self._get_pending_nonce(self.oracle_address))
                signed_tx = self._sign_tx(audit_input, tx_nonce)
            except Exception as exc:
                err_name = _decode_custom_error_name(self.ctx.cache_audit_registry.abi, exc)
                if err_name == "EnforcedPause":
                    return self._mark_terminal(
                        job=job,
                        lease_token=lease_token,
                        status="blocked_paused",
                        error_message="CacheAuditRegistry reverted with EnforcedPause during gas estimation",
                        now=now,
                    )
                if err_name in {"AccessControlUnauthorizedAccount", "InvalidReport"}:
                    return self._mark_terminal(
                        job=job,
                        lease_token=lease_token,
                        status="failed_permanent",
                        error_message=f"Contract pre-flight rejected with {err_name}: {exc}",
                        now=now,
                    )
                return self._schedule_retry(
                    job=job, lease_token=lease_token, error_message=f"RPC sign/estimate error: {exc}", now=now
                )

            # Step 9: Persist (tx_hash, tx_nonce, signed_raw_tx_hex, status='submitted') and COMMIT BEFORE broadcast!
            with get_connection(self.database_url) as conn:
                job = mark_oracle_job_submitted(
                    conn,
                    job_id=int(job["job_id"]),
                    chain_id=self.chain_id,
                    deployment_id=self.deployment_id,
                    audit_registry_address=self.audit_registry_address,
                    worker_id=self.worker_id,
                    lease_token=lease_token,
                    tx_hash=signed_tx.tx_hash,
                    tx_nonce=signed_tx.tx_nonce,
                    signed_raw_tx_hex=signed_tx.signed_raw_tx_hex,
                    now=now,
                )

            # Step 10: Broadcast ONLY after PostgreSQL COMMIT succeeded.
            raw_bytes = bytes.fromhex(signed_tx.signed_raw_tx_hex.removeprefix("0x"))
            try:
                broadcast_hash = self._broadcast(raw_bytes)
                if broadcast_hash.lower() != signed_tx.tx_hash.lower():
                    raise OracleServiceError(
                        f"Broadcast hash ({broadcast_hash}) != persisted tx_hash ({signed_tx.tx_hash})"
                    )
            except Exception as exc:
                # Outcome is UNKNOWN (tx may have reached node despite RPC drop): keep 'submitted'!
                LOGGER.warning("Broadcast error for job %s (tx_hash=%s): %s", job["job_id"], signed_tx.tx_hash, exc)
                return self._schedule_retry(
                    job=job,
                    lease_token=lease_token,
                    error_message=f"RPC broadcast error (outcome unknown): {exc}",
                    now=now,
                )

        # Step 11-13: Wait for receipt, verify event + getAuditId + 11 AuditRecord fields + isModelRegistered.
        try:
            receipt = self._wait_receipt(signed_tx.tx_hash, self.receipt_wait_seconds)
        except (TimeExhausted, Exception) as exc:
            return self._schedule_retry(
                job=job,
                lease_token=lease_token,
                error_message=f"Receipt wait failed (tx_hash={signed_tx.tx_hash}, outcome unknown): {exc}",
                now=now,
            )

        if int(receipt["status"]) != 1:
            return self._mark_terminal(
                job=job,
                lease_token=lease_token,
                status="failed_permanent",
                error_message=f"Published tx {signed_tx.tx_hash} reverted on-chain (receipt.status=0)",
                tx_outcome_confirmed_reverted=True,
                now=now,
            )

        audit_id = _extract_verified_audit_from_receipt(
            self.ctx,
            receipt,
            expected_tx_hash=signed_tx.tx_hash,
            expected_audit_registry=self.audit_registry_address,
            expected_image_id=int(job["image_id"]),
            expected_report_hash=report_hash_bytes,
        )
        try:
            chain_audit_id = self._get_audit_id(report_hash_bytes)
        except Exception as exc:
            return self._schedule_retry(
                job=job,
                lease_token=lease_token,
                error_message=f"RPC getAuditId verification error after receipt: {exc}",
                now=now,
            )
        if chain_audit_id != audit_id:
            raise OracleServiceError(
                f"Receipt auditId {audit_id} does not match CacheAuditRegistry.getAuditId(reportHash)"
            )

        return self._confirm_against_onchain_audit(
            job=job,
            lease_token=lease_token,
            audit_id=audit_id,
            tx_hash=signed_tx.tx_hash,
            input_bytes=in_bytes,
            report_bytes=rep_bytes,
            report_uri=report_uri,
            now=now,
        )


def _resolve_scoped_cold_dir(cold_root: Path, *, chain_id: int, deployment_id: str) -> Path:
    """Resolve and verify scope-isolated cold storage directory <cold_root>/<chain_id>/<deployment_id>."""
    cid = int(chain_id)
    if cid < 1:
        raise OracleReportError(f"chain_id must be >= 1, got {chain_id!r}")
    safe_dep = validate_safe_deployment_id(deployment_id)
    root = cold_root.resolve()
    scoped = (root / str(cid) / safe_dep).resolve()
    if scoped == root or not scoped.is_relative_to(root):
        raise OracleReportError(f"Scoped cold directory escapes cold_root: {scoped}")
    return scoped


def _run_cli_demo(args: argparse.Namespace) -> int:
    """Reproducible CLI demonstration of real ML Oracle Service on local Hardhat + Kubo + PostgreSQL."""
    # Validate explicit --deployment-id BEFORE any filesystem, env, DB, or RPC operations!
    explicit_deployment_id = (
        validate_safe_deployment_id(args.deployment_id) if args.deployment_id is not None else None
    )

    if not os.environ.get("DATABASE_URL"):
        load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    load_env_file(REPO_ROOT / ".env")

    manifest_path = Path(args.deployment) if args.deployment else get_manifest_path(REPO_ROOT, "localhost")
    deployment_id = (
        explicit_deployment_id
        if explicit_deployment_id is not None
        else derive_deployment_id_from_manifest(manifest_path)
    )
    deployment_id = validate_safe_deployment_id(deployment_id)

    ctx = load_deployment(manifest_path, REPO_ROOT, rpc_url=args.rpc_url, load_env_signers=False)
    if ctx.chain_id != LOCAL_CHAIN_ID:
        raise OracleServiceError(f"CLI demo allows localhost ({LOCAL_CHAIN_ID}) only, got {ctx.chain_id}")

    oracle_address = get_active_oracle(ctx)
    oracle_pk = resolve_oracle_private_key(expected_oracle_address=oracle_address, chain_id=ctx.chain_id)

    db_url = resolve_database_url(args.database_url)
    init_schema(db_url)

    forecaster = load_verified_oracle_forecaster(
        artifacts_dir=DEFAULT_ARTIFACTS_DIR,
        trusted_manifest_path=DEFAULT_TRUSTED_MANIFEST_PATH,
        expected_model_sha256=EXPECTED_PRODUCTION_MODEL_SHA256,
    )

    onchain_image_id = int(args.image_id)
    if not image_exists(ctx, onchain_image_id):
        raise OracleServiceError(
            f"Image #{onchain_image_id} is not registered on-chain in ImageRegistry ({ctx.image_registry.address}). "
            "Run scripts/seed_demo.py --network localhost first."
        )

    # Ensure on-chain image metadata exists in PostgreSQL catalog for this deployment scope
    # using ACTUAL encrypted/plaintext sizes and a scope-isolated cold storage path (ready for LAB3-08).
    onchain_img = get_image_record(ctx, onchain_image_id)
    with get_connection(db_url) as conn:
        existing_img = get_image(
            conn,
            chain_id=ctx.chain_id,
            deployment_id=deployment_id,
            registry_address=ctx.image_registry.address,
            image_id=onchain_image_id,
        )
        if existing_img is None:
            encrypted_bytes = ipfs_cat(onchain_img["cid"], api_url=args.ipfs_api_url)
            if len(encrypted_bytes) <= MIN_ENCRYPTED_SIZE or not encrypted_bytes.startswith(HEADER_AAD):
                raise OracleServiceError(
                    f"Encrypted blob for on-chain image #{onchain_image_id} (cid={onchain_img['cid']}) "
                    "does not match HIMG AES-256-GCM binary format"
                )
            encrypted_size_bytes = len(encrypted_bytes)
            plaintext_size_bytes = encrypted_size_bytes - MIN_ENCRYPTED_SIZE

            cold_root = Path(os.getenv("COLD_STORAGE_DIR", str(REPO_ROOT / "runtime" / "cold")))
            scoped_cold_dir = _resolve_scoped_cold_dir(
                cold_root, chain_id=ctx.chain_id, deployment_id=deployment_id
            )
            saved_cold_path = save_cold_copy(scoped_cold_dir, onchain_img["cid"], encrypted_bytes)
            resolved_cold_file = saved_cold_path.resolve()
            if not resolved_cold_file.is_relative_to(scoped_cold_dir):
                raise OracleReportError(
                    f"Saved cold copy path {resolved_cold_file} escapes allowed scope {scoped_cold_dir}"
                )
            cold_rel = (
                resolved_cold_file.relative_to(REPO_ROOT.resolve()).as_posix()
                if resolved_cold_file.is_relative_to(REPO_ROOT.resolve())
                else str(resolved_cold_file)
            )
            insert_image(
                conn,
                chain_id=ctx.chain_id,
                deployment_id=deployment_id,
                registry_address=ctx.image_registry.address,
                image_id=onchain_image_id,
                owner_address=onchain_img["owner"],
                title=f"On-chain Image #{onchain_image_id}",
                mime_type="image/png",
                size_bytes=plaintext_size_bytes,
                encrypted_size_bytes=encrypted_size_bytes,
                cid=onchain_img["cid"],
                original_hash=onchain_img["original_hash"].hex(),
                cold_path=cold_rel,
                dataset_image_id=args.dataset_image_id if args.mode == "synthetic_demo" else None,
                registered_at=datetime.fromtimestamp(onchain_img["registered_at"], tz=timezone.utc),
            )

    service = OracleService(
        database_url=db_url,
        deployment_ctx=ctx,
        deployment_id=deployment_id,
        oracle_address=oracle_address,
        oracle_private_key=oracle_pk,
        forecaster=forecaster,
        ipfs_api_url=args.ipfs_api_url,
    )

    forecast_d = date.fromisoformat(args.forecast_date)
    should_cache = args.should_cache.lower() == "true"

    prepared = service.request_audit(
        onchain_image_id=onchain_image_id,
        mode=args.mode,
        forecast_date=forecast_d,
        should_cache=should_cache,
        decision_source=args.decision_source,
        dataset_image_id=args.dataset_image_id if args.mode == "synthetic_demo" else None,
    )
    target_job_id = int(prepared.job["job_id"])

    if prepared.job["status"] == "confirmed":
        # Idempotent repeat run: exact requested job was already confirmed earlier!
        audit_id = int(prepared.job["audit_id"])
        tx_hash = str(prepared.job["tx_hash"])
        report_uri = str(prepared.job["report_uri"])
        reused_existing = True
    else:
        proc_res = service.process_job(target_job_id)
        if (
            proc_res is None
            or proc_res.job_id != target_job_id
            or proc_res.status != "confirmed"
            or proc_res.audit_id is None
        ):
            raise OracleServiceError(f"Requested oracle job #{target_job_id} did not confirm: {proc_res}")
        audit_id = proc_res.audit_id
        tx_hash = str(proc_res.tx_hash)
        report_uri = str(proc_res.report_uri)
        reused_existing = proc_res.reconciled_existing

    # Independently fetch report from IPFS and verify SHA-256 + all 11 fields against blockchain!
    cid = report_uri.removeprefix("ipfs://")
    ipfs_report_bytes = ipfs_cat(cid, api_url=args.ipfs_api_url)
    onchain_audit = get_audit_record(ctx, audit_id)
    verification = verify_offchain_report_against_audit(
        report_bytes=ipfs_report_bytes,
        input_bytes=prepared.input_bytes,
        onchain_audit=onchain_audit,
        expected_oracle_address=oracle_address,
        expected_report_uri=report_uri,
    )
    model_registered = _is_model_registered(ctx, forecaster.model_version_bytes32)

    summary = {
        "deployment_id": deployment_id,
        "chain_id": ctx.chain_id,
        "onchain_image_id": onchain_image_id,
        "mode": args.mode,
        "dataset_image_id": args.dataset_image_id if args.mode == "synthetic_demo" else None,
        "forecast_date": forecast_d.isoformat(),
        "idempotency_key": prepared.job["idempotency_key"],
        "job_id": prepared.job["job_id"],
        "job_created": prepared.created,
        "reused_existing_audit": reused_existing,
        "features": prepared.input_payload["features"],
        "model_sha256": forecaster.model_sha256,
        "prediction": prepared.report_payload["prediction"],
        "shap": prepared.report_payload["shap"],
        "caching_decision": prepared.report_payload["cachingDecision"],
        "input_data_hash": "0x" + prepared.input_data_hash_hex,
        "report_hash": "0x" + prepared.report_hash_hex,
        "ipfs_cid": cid,
        "report_uri": report_uri,
        "tx_hash": tx_hash,
        "audit_id": audit_id,
        "is_model_registered": model_registered,
        "integrity_verification": verification,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Real ML Oracle Service CLI (LAB3-07, local Hardhat + Kubo + PostgreSQL)."
    )
    parser.add_argument("--image-id", type=int, default=1, help="Registered on-chain ImageRegistry imageId")
    parser.add_argument(
        "--mode",
        choices=("synthetic_demo", "live_runtime"),
        default="synthetic_demo",
        help="Feature source mode (default: synthetic_demo on VAL_SELECT)",
    )
    parser.add_argument("--dataset-image-id", type=int, default=783, help="Lab 1 dataset_image_id (synthetic_demo)")
    parser.add_argument("--forecast-date", default="2026-10-05", help="UTC date YYYY-MM-DD (VAL_SELECT for demo)")
    parser.add_argument(
        "--should-cache",
        choices=("true", "false"),
        default="true",
        help="Explicit caching decision (never coerced from None)",
    )
    parser.add_argument(
        "--decision-source",
        choices=("operator_demo", "cache_planner"),
        default="operator_demo",
        help="Source of should_cache decision",
    )
    parser.add_argument("--deployment", default=None, help="Path to local-deployment.json manifest")
    parser.add_argument("--deployment-id", default=None, help="Explicit path-safe deployment_id")
    parser.add_argument("--rpc-url", default=None, help="Override local Hardhat RPC URL")
    parser.add_argument("--ipfs-api-url", default=DEFAULT_IPFS_API_URL, help="Local IPFS Kubo API URL")
    parser.add_argument("--database-url", default=None, help="Override DATABASE_URL")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    return _run_cli_demo(args)


if __name__ == "__main__":
    raise SystemExit(main())
