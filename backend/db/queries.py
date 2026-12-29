"""Direct parameterized PostgreSQL queries for all 9 Hybrid Storage tables.

Design rules:
- Direct parameterized psycopg queries only (zero dynamic SQL concatenation).
- Mandatory deployment scoping: (chain_id, deployment_id, <contract_address>).
  No function allows querying image metadata or access history by a bare image_id.
- Exact Ethereum uint256/uint64 validation and Decimal -> int normalization on read.
- Canonical lowercase SHA-256 (64 hex chars) and Ethereum addresses (0x + 40 hex chars).
- Explicit UTC date/timestamp semantics independent of SQL session timezone.
- Lease-fenced single-worker transitions for oracle_jobs with immutable tx_nonce.
"""

from __future__ import annotations

import hashlib
import math
import re
import secrets
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from ml.config import FEATURE_COLUMNS
from ml.inference import FeatureValidationError, SHAP_ADDITIVITY_TOL, validate_feature_record

UINT256_MAX = (1 << 256) - 1
UINT64_MAX = (1 << 64) - 1

_ETH_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SHA256_HEX_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
_RAW_TX_HEX_RE = re.compile(r"^0x[0-9a-fA-F]+$")

_ALLOWED_PLAN_MODES = frozenset({"live_runtime", "synthetic_demo"})
_INT_COLUMNS = frozenset(
    {
        "chain_id",
        "image_id",
        "confirmed_image_id",
        "audit_id",
        "tx_nonce",
        "block_number",
        "last_synced_block",
    }
)


class QueryValidationError(ValueError):
    """Raised when query arguments violate schema, scope, or Ethereum type invariants."""


class StateTransitionError(RuntimeError):
    """Raised when an invalid upload or oracle job state/lease transition is attempted."""


# ---------------------------------------------------------------------------
# Strict input validation & row normalization helpers
# ---------------------------------------------------------------------------


def normalize_uint256(value: int, name: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QueryValidationError(f"{name} must be an integer, got {type(value).__name__}")
    min_val = 0 if allow_zero else 1
    if value < min_val or value > UINT256_MAX:
        raise QueryValidationError(f"{name} must be in [{min_val}, 2^256 - 1]")
    return value


def normalize_uint64(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QueryValidationError(f"{name} must be an integer, got {type(value).__name__}")
    if value < 0 or value > UINT64_MAX:
        raise QueryValidationError(f"{name} must be in [0, 2^64 - 1]")
    return value


def normalize_eth_address(value: str, name: str) -> str:
    if not isinstance(value, str) or not _ETH_ADDRESS_RE.match(value.strip()):
        raise QueryValidationError(f"{name} must be a valid 0x-prefixed 20-byte hex address")
    return value.strip().lower()


def normalize_tx_hash(value: str, name: str = "tx_hash") -> str:
    if not isinstance(value, str) or not _TX_HASH_RE.match(value.strip()):
        raise QueryValidationError(f"{name} must be a valid 0x-prefixed 32-byte hex hash")
    return value.strip().lower()


def normalize_sha256_hex(value: str, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_HEX_RE.match(value.strip()):
        raise QueryValidationError(f"{name} must be a 64-character hex SHA-256 digest (optional 0x)")
    cleaned = value.strip().lower()
    return cleaned[2:] if cleaned.startswith("0x") else cleaned


def normalize_raw_tx_hex(value: str, name: str = "signed_raw_tx_hex") -> str:
    if not isinstance(value, str) or not _RAW_TX_HEX_RE.match(value.strip()):
        raise QueryValidationError(f"{name} must be a non-empty 0x-prefixed hex payload")
    cleaned = value.strip().lower()
    if len(cleaned) % 2 != 0:
        raise QueryValidationError(f"{name} must contain an even number of hex characters")
    return cleaned


def normalize_deployment_id(value: str) -> str:
    if not isinstance(value, str):
        raise QueryValidationError("deployment_id must be a non-empty string")
    cleaned = value.strip()
    if not (1 <= len(cleaned) <= 128):
        raise QueryValidationError("deployment_id length must be between 1 and 128 characters")
    return cleaned


def _normalize_worker_lease(worker_id: str, lease_token: str) -> tuple[str, str]:
    if not isinstance(worker_id, str) or not (1 <= len(worker_id.strip()) <= 128):
        raise QueryValidationError("worker_id must be 1..128 non-blank characters")
    if not isinstance(lease_token, str) or not (16 <= len(lease_token.strip()) <= 128):
        raise QueryValidationError("lease_token must be 16..128 non-blank characters")
    return worker_id.strip(), lease_token.strip()


def ensure_utc_datetime(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise QueryValidationError(f"{name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise QueryValidationError(f"{name} must be timezone-aware (UTC required)")
    return value.astimezone(timezone.utc)


def ensure_utc_date(value: date, name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise QueryValidationError(f"{name} must be a datetime.date instance")
    return value


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return ensure_utc_datetime(now, "now")


def _validate_finite_float(value: float | int, name: str, *, allow_negative: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QueryValidationError(f"{name} must be a finite real number")
    fval = float(value)
    if not math.isfinite(fval):
        raise QueryValidationError(f"{name} must be finite (no NaN or Inf)")
    if not allow_negative and fval < 0.0:
        raise QueryValidationError(f"{name} must be >= 0")
    return fval


def _validate_shap_contributions(
    shap_values: Sequence[Mapping[str, Any]],
    *,
    base_value: float,
    raw_prediction: float,
) -> list[dict[str, Any]]:
    if isinstance(shap_values, (str, bytes, Mapping)) or not isinstance(shap_values, Sequence):
        raise QueryValidationError("shap_values must be a 5-element sequence of feature contribution dicts")
    if len(shap_values) != len(FEATURE_COLUMNS):
        raise QueryValidationError(f"shap_values must contain exactly {len(FEATURE_COLUMNS)} entries")

    seen_features: set[str] = set()
    normalized: list[dict[str, Any]] = []
    shap_sum = 0.0
    for idx, entry in enumerate(shap_values):
        if not isinstance(entry, Mapping):
            raise QueryValidationError(f"shap_values[{idx}] must be a mapping")
        feat = entry.get("feature")
        if feat not in FEATURE_COLUMNS:
            raise QueryValidationError(f"shap_values[{idx}].feature '{feat}' is not in {FEATURE_COLUMNS}")
        if feat in seen_features:
            raise QueryValidationError(f"Duplicate feature '{feat}' in shap_values")
        seen_features.add(feat)
        val = _validate_finite_float(entry.get("shap_value"), f"shap_values[{idx}].shap_value")  # type: ignore[arg-type]
        shap_sum += val
        item = dict(entry)
        item["shap_value"] = val
        if "abs_shap_value" in item:
            item["abs_shap_value"] = _validate_finite_float(
                item["abs_shap_value"], f"shap_values[{idx}].abs_shap_value", allow_negative=False
            )
        if "value" in item:
            item["value"] = _validate_finite_float(
                item["value"], f"shap_values[{idx}].value", allow_negative=False
            )
        normalized.append(item)

    if seen_features != set(FEATURE_COLUMNS):
        raise QueryValidationError(f"shap_values must cover all features {FEATURE_COLUMNS}")

    additivity_err = abs((base_value + shap_sum) - raw_prediction)
    if not math.isfinite(additivity_err) or additivity_err >= SHAP_ADDITIVITY_TOL:
        raise QueryValidationError(
            f"SHAP additivity check failed: |base_value + sum(shap) - raw_prediction| = "
            f"{additivity_err:.3e} >= {SHAP_ADDITIVITY_TOL:.1e}"
        )
    return normalized


def _normalize_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    normalized: dict[str, Any] = {}
    for key, val in row.items():
        if key in _INT_COLUMNS and isinstance(val, Decimal):
            normalized[key] = int(val)
        elif isinstance(val, datetime) and val.tzinfo is not None:
            normalized[key] = val.astimezone(timezone.utc)
        else:
            normalized[key] = val
    return normalized


def _normalize_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in (_normalize_row(row) for row in rows) if r is not None]


# ---------------------------------------------------------------------------
# 1. auth_nonces
# ---------------------------------------------------------------------------


def create_auth_nonce(
    conn: psycopg.Connection,
    *,
    nonce: str,
    wallet_address: str,
    chain_id: int,
    expires_at: datetime,
    deployment_id: str = "default",
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """Store a fresh wallet sign-in nonce bound to wallet, chain_id, and deployment_id."""
    if not isinstance(nonce, str) or not (16 <= len(nonce) <= 128):
        raise QueryValidationError("nonce length must be between 16 and 128 characters")
    wallet = normalize_eth_address(wallet_address, "wallet_address")
    cid = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    created = _utc_now(created_at)
    expires = ensure_utc_datetime(expires_at, "expires_at")
    if expires <= created:
        raise QueryValidationError("expires_at must be strictly after created_at")

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO auth_nonces (nonce, wallet_address, chain_id, deployment_id, created_at, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING nonce, wallet_address, chain_id, deployment_id, created_at, expires_at, used_at
            """,
            (nonce, wallet, cid, dep, created, expires),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def get_auth_nonce(conn: psycopg.Connection, *, nonce: str) -> dict[str, Any] | None:
    """Fetch a stored auth nonce row by its primary key."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT nonce, wallet_address, chain_id, deployment_id, created_at, expires_at, used_at
            FROM auth_nonces
            WHERE nonce = %s
            """,
            (nonce,),
        )
        return _normalize_row(cur.fetchone())


def redeem_auth_nonce(
    conn: psycopg.Connection,
    *,
    nonce: str,
    wallet_address: str,
    chain_id: int,
    deployment_id: str = "default",
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Atomically redeem a valid, unexpired, unused nonce for the exact wallet and chain.

    Returns the updated row on first successful redemption, or None if the nonce does
    not exist, belongs to another wallet/chain/deployment, is expired, or was already used.
    """
    wallet = normalize_eth_address(wallet_address, "wallet_address")
    cid = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE auth_nonces
            SET used_at = %s
            WHERE nonce = %s
              AND wallet_address = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND used_at IS NULL
              AND expires_at > %s
            RETURNING nonce, wallet_address, chain_id, deployment_id, created_at, expires_at, used_at
            """,
            (ts, nonce, wallet, cid, dep, ts),
        )
        return _normalize_row(cur.fetchone())


# ---------------------------------------------------------------------------
# 2 & 3. pending_uploads and images
# ---------------------------------------------------------------------------


def create_pending_upload(
    conn: psycopg.Connection,
    *,
    upload_id: str,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    owner_address: str,
    title: str,
    mime_type: str,
    size_bytes: int,
    encrypted_size_bytes: int,
    cid: str,
    original_hash: str,
    cold_path: str,
    staging_key_path: str,
    expires_at: datetime,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """Create a pending non-custodial upload record prior to wallet registerImage tx."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    owner = normalize_eth_address(owner_address, "owner_address")
    orig_hash = normalize_sha256_hex(original_hash, "original_hash")
    created = _utc_now(created_at)
    expires = ensure_utc_datetime(expires_at, "expires_at")

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pending_uploads (
                upload_id, chain_id, deployment_id, registry_address, owner_address,
                title, mime_type, size_bytes, encrypted_size_bytes, cid, original_hash,
                cold_path, staging_key_path, status, created_at, expires_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s)
            RETURNING *
            """,
            (
                upload_id,
                cid_num,
                dep,
                reg,
                owner,
                title,
                mime_type,
                size_bytes,
                encrypted_size_bytes,
                cid,
                orig_hash,
                cold_path,
                staging_key_path,
                created,
                expires,
                created,
            ),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def get_pending_upload(
    conn: psycopg.Connection,
    *,
    upload_id: str,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
) -> dict[str, Any] | None:
    """Fetch a pending upload strictly within its deployment scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM pending_uploads
            WHERE upload_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
            """,
            (upload_id, cid_num, dep, reg),
        )
        return _normalize_row(cur.fetchone())


def begin_confirm_pending_upload(
    conn: psycopg.Connection,
    *,
    upload_id: str,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    owner_address: str,
    confirmed_image_id: int,
    confirmed_tx_hash: str,
    title: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Phase 1 of upload confirmation: claim (image_id, tx_hash) in 'confirming' state.

    Keeping 'confirming' distinct from 'confirmed' ensures a crash between DB claim,
    filesystem AES-key move, and images metadata insert never falsely marks an
    incomplete upload as 'confirmed'. Retrying the exact same upload_id + owner +
    tx_hash + image_id is idempotent and returns recovery status.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    owner = normalize_eth_address(owner_address, "owner_address")
    img_id = normalize_uint256(confirmed_image_id, "confirmed_image_id")
    tx_hash = normalize_tx_hash(confirmed_tx_hash, "confirmed_tx_hash")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM pending_uploads
            WHERE upload_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
            FOR UPDATE
            """,
            (upload_id, cid_num, dep, reg),
        )
        existing = _normalize_row(cur.fetchone())
        if existing is None:
            raise LookupError(f"Pending upload '{upload_id}' not found in deployment scope")
        if existing["owner_address"] != owner:
            raise StateTransitionError("Pending upload belongs to a different owner_address")

        status = existing["status"]
        if status == "pending":
            new_title = title if title is not None else existing["title"]
            cur.execute(
                """
                UPDATE pending_uploads
                SET status = 'confirming',
                    title = %s,
                    confirmed_image_id = %s,
                    confirmed_tx_hash = %s,
                    updated_at = %s
                WHERE upload_id = %s
                  AND chain_id = %s
                  AND deployment_id = %s
                  AND registry_address = %s
                  AND status = 'pending'
                RETURNING *
                """,
                (new_title, img_id, tx_hash, ts, upload_id, cid_num, dep, reg),
            )
            updated = _normalize_row(cur.fetchone())
            assert updated is not None
            return {"upload": updated, "state": "claimed_for_confirmation"}

        if status in {"confirming", "confirmed"}:
            if existing["confirmed_tx_hash"] == tx_hash and existing["confirmed_image_id"] == img_id:
                return {
                    "upload": existing,
                    "state": "already_confirming" if status == "confirming" else "already_confirmed",
                }
            raise StateTransitionError(
                f"Upload '{upload_id}' is already bound to a different tx_hash or image_id"
            )

        raise StateTransitionError(f"Cannot confirm upload '{upload_id}' from terminal status '{status}'")


def finalize_pending_upload_and_upsert_image(
    conn: psycopg.Connection,
    *,
    upload_id: str,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    owner_address: str,
    confirmed_image_id: int,
    confirmed_tx_hash: str,
    dataset_image_id: int | None = None,
    confirmed_at: datetime | None = None,
) -> dict[str, Any]:
    """Phase 2 of upload confirmation: insert images metadata and mark upload 'confirmed'.

    Should be invoked only after the upload service has moved the staging AES key to its
    final scope-isolated path on disk. Safe to retry idempotently for the same operation.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    owner = normalize_eth_address(owner_address, "owner_address")
    img_id = normalize_uint256(confirmed_image_id, "confirmed_image_id")
    tx_hash = normalize_tx_hash(confirmed_tx_hash, "confirmed_tx_hash")
    ts = _utc_now(confirmed_at)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM pending_uploads
            WHERE upload_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
            FOR UPDATE
            """,
            (upload_id, cid_num, dep, reg),
        )
        upload = _normalize_row(cur.fetchone())
        if upload is None:
            raise LookupError(f"Pending upload '{upload_id}' not found in deployment scope")
        if upload["owner_address"] != owner:
            raise StateTransitionError("Pending upload belongs to a different owner_address")
        if upload["status"] not in {"confirming", "confirmed"}:
            raise StateTransitionError(
                f"Upload '{upload_id}' must be in 'confirming' or 'confirmed' state before finalization, "
                f"got '{upload['status']}'"
            )
        if upload["confirmed_tx_hash"] != tx_hash or upload["confirmed_image_id"] != img_id:
            raise StateTransitionError("Mismatched confirmed_tx_hash or confirmed_image_id")

        cur.execute(
            """
            INSERT INTO images (
                chain_id, deployment_id, registry_address, image_id, owner_address,
                title, mime_type, size_bytes, encrypted_size_bytes, cid, original_hash,
                cold_path, dataset_image_id, registered_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (chain_id, deployment_id, registry_address, image_id) DO NOTHING
            RETURNING *
            """,
            (
                cid_num,
                dep,
                reg,
                img_id,
                owner,
                upload["title"],
                upload["mime_type"],
                upload["size_bytes"],
                upload["encrypted_size_bytes"],
                upload["cid"],
                upload["original_hash"],
                upload["cold_path"],
                dataset_image_id,
                ts,
            ),
        )
        image_row = _normalize_row(cur.fetchone())
        if image_row is None:
            cur.execute(
                """
                SELECT *
                FROM images
                WHERE chain_id = %s
                  AND deployment_id = %s
                  AND registry_address = %s
                  AND image_id = %s
                """,
                (cid_num, dep, reg, img_id),
            )
            image_row = _normalize_row(cur.fetchone())
            assert image_row is not None
            if (
                image_row["owner_address"] != owner
                or image_row["cid"] != upload["cid"]
                or image_row["original_hash"] != upload["original_hash"]
            ):
                raise StateTransitionError("Existing images row conflicts with pending upload metadata")

        if upload["status"] == "confirming":
            cur.execute(
                """
                UPDATE pending_uploads
                SET status = 'confirmed',
                    confirmed_at = %s,
                    updated_at = %s
                WHERE upload_id = %s
                  AND chain_id = %s
                  AND deployment_id = %s
                  AND registry_address = %s
                  AND status = 'confirming'
                RETURNING *
                """,
                (ts, ts, upload_id, cid_num, dep, reg),
            )
            upload = _normalize_row(cur.fetchone())
            assert upload is not None

    return {"upload": upload, "image": image_row}


def mark_pending_upload_status(
    conn: psycopg.Connection,
    *,
    upload_id: str,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    target_status: str,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Transition an unconfirmed 'pending' upload to 'expired' or 'cancelled'."""
    if target_status not in {"expired", "cancelled"}:
        raise QueryValidationError("target_status must be 'expired' or 'cancelled'")
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE pending_uploads
            SET status = %s,
                updated_at = %s
            WHERE upload_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND status = 'pending'
            RETURNING *
            """,
            (target_status, ts, upload_id, cid_num, dep, reg),
        )
        return _normalize_row(cur.fetchone())


def list_recoverable_pending_uploads(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return uploads in 'confirming' state or expired 'pending' uploads awaiting reconciliation."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM pending_uploads
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND (
                  status = 'confirming'
                  OR (status = 'pending' AND expires_at <= %s)
              )
            ORDER BY created_at ASC
            """,
            (cid_num, dep, reg, ts),
        )
        return _normalize_rows(cur.fetchall())


def insert_image(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    image_id: int,
    owner_address: str,
    title: str,
    mime_type: str,
    size_bytes: int,
    encrypted_size_bytes: int,
    cid: str,
    original_hash: str,
    cold_path: str,
    dataset_image_id: int | None = None,
    registered_at: datetime | None = None,
) -> dict[str, Any]:
    """Insert an image metadata row scoped to (chain_id, deployment_id, registry_address, image_id)."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    img_id = normalize_uint256(image_id, "image_id")
    owner = normalize_eth_address(owner_address, "owner_address")
    orig_hash = normalize_sha256_hex(original_hash, "original_hash")
    reg_at = _utc_now(registered_at)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO images (
                chain_id, deployment_id, registry_address, image_id, owner_address,
                title, mime_type, size_bytes, encrypted_size_bytes, cid, original_hash,
                cold_path, dataset_image_id, registered_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                cid_num,
                dep,
                reg,
                img_id,
                owner,
                title,
                mime_type,
                size_bytes,
                encrypted_size_bytes,
                cid,
                orig_hash,
                cold_path,
                dataset_image_id,
                reg_at,
            ),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def get_image(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    image_id: int,
) -> dict[str, Any] | None:
    """Fetch image metadata strictly within (chain_id, deployment_id, registry_address)."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    img_id = normalize_uint256(image_id, "image_id")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM images
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND image_id = %s
            """,
            (cid_num, dep, reg, img_id),
        )
        return _normalize_row(cur.fetchone())


def list_images(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    owner_address: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List image metadata rows strictly inside the requested deployment scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    owner = normalize_eth_address(owner_address, "owner_address") if owner_address is not None else None

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM images
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND (%s::text IS NULL OR owner_address = %s)
            ORDER BY image_id ASC
            LIMIT %s OFFSET %s
            """,
            (cid_num, dep, reg, owner, owner, limit, offset),
        )
        return _normalize_rows(cur.fetchall())


# ---------------------------------------------------------------------------
# 4. access_log & historical ML features
# ---------------------------------------------------------------------------


def record_access_log(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    image_id: int,
    request_type: str,
    status: str,
    source: str,
    duration_ms: int,
    bytes_served: int,
    requester_address: str | None = None,
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """Append a single runtime access or prefetch telemetry event to access_log."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    img_id = normalize_uint256(image_id, "image_id")
    requester = normalize_eth_address(requester_address, "requester_address") if requester_address is not None else None
    ts = _utc_now(timestamp)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO access_log (
                chain_id, deployment_id, registry_address, image_id, timestamp,
                requester_address, request_type, status, source, duration_ms, bytes_served
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                cid_num,
                dep,
                reg,
                img_id,
                ts,
                requester,
                request_type,
                status,
                source,
                duration_ms,
                bytes_served,
            ),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def get_daily_user_demand(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    image_id: int,
    start_date: date,
    end_date: date,
) -> dict[date, int]:
    """Return UTC daily counts of successful user accesses in [start_date, end_date] inclusive.

    Strictly counts ONLY request_type = 'user' AND status = 'success'.
    Uses explicit AT TIME ZONE 'UTC' boundaries so results are completely independent
    of the PostgreSQL session timezone.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    img_id = normalize_uint256(image_id, "image_id")
    start_d = ensure_utc_date(start_date, "start_date")
    end_d = ensure_utc_date(end_date, "end_date")
    if end_d < start_d:
        raise QueryValidationError("end_date must be >= start_date")

    start_ts_utc = datetime(start_d.year, start_d.month, start_d.day, tzinfo=timezone.utc)
    end_exclusive_utc = datetime(end_d.year, end_d.month, end_d.day, tzinfo=timezone.utc) + timedelta(days=1)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                (timestamp AT TIME ZONE 'UTC')::date AS utc_date,
                COUNT(*)::bigint AS demand_count
            FROM access_log
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND image_id = %s
              AND request_type = 'user'
              AND status = 'success'
              AND timestamp >= %s
              AND timestamp < %s
            GROUP BY (timestamp AT TIME ZONE 'UTC')::date
            ORDER BY utc_date ASC
            """,
            (cid_num, dep, reg, img_id, start_ts_utc, end_exclusive_utc),
        )
        rows = cur.fetchall()
    return {row["utc_date"]: int(row["demand_count"]) for row in rows}


def get_completed_user_served_bytes(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    before_date: date,
    lookback_days: int = 7,
) -> dict[str, Any]:
    """Sum successful user-served bytes over ALL observed completed UTC days before before_date.

    Temporal & unit semantics (NFR-03):
    - Counts ONLY ``request_type = 'user' AND status = 'success'`` in
      ``[effective_start, before_date)`` where ``effective_start = max(before_date - lookback_days,
      first_full_observed_date_of_catalog)``.
    - Observed completed days with zero user requests are explicitly included as 0 in the
      denominator ``observed_days`` (never dividing only by positive-traffic days).
    - Never reads requests on or after ``before_date`` (strictly leakage-free).
    - Reconciles units by returning ``total_user_bytes`` (logged ``access_log.bytes_served``),
      ``total_user_plaintext_bytes`` (``images.size_bytes``), and ``total_user_encrypted_bytes``
      (``images.encrypted_size_bytes``).
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    target_d = ensure_utc_date(before_date, "before_date")
    if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or lookback_days < 1:
        raise QueryValidationError("lookback_days must be an integer >= 1")

    start_d = target_d - timedelta(days=lookback_days)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT MIN(registered_at) AS min_registered_at
            FROM images
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
            """,
            (cid_num, dep, reg),
        )
        reg_row = cur.fetchone()

    min_registered_at = reg_row["min_registered_at"] if reg_row is not None else None
    if min_registered_at is None:
        return {
            "start_date": start_d,
            "effective_start_date": None,
            "end_date_exclusive": target_d,
            "lookback_days": lookback_days,
            "observed_days": 0,
            "active_traffic_days": 0,
            "total_user_bytes": 0,
            "total_user_plaintext_bytes": 0,
            "total_user_encrypted_bytes": 0,
            "total_user_requests": 0,
            "avg_daily_user_bytes": 0.0,
            "avg_daily_user_plaintext_bytes": 0.0,
            "avg_daily_user_encrypted_bytes": 0.0,
            "daily_bytes": {},
        }

    scope_first_full_day, _ = _first_full_utc_observation_date(
        ensure_utc_datetime(min_registered_at, "min_registered_at")
    )
    effective_start = max(start_d, scope_first_full_day)
    if effective_start >= target_d:
        return {
            "start_date": start_d,
            "effective_start_date": effective_start,
            "end_date_exclusive": target_d,
            "lookback_days": lookback_days,
            "observed_days": 0,
            "active_traffic_days": 0,
            "total_user_bytes": 0,
            "total_user_plaintext_bytes": 0,
            "total_user_encrypted_bytes": 0,
            "total_user_requests": 0,
            "avg_daily_user_bytes": 0.0,
            "avg_daily_user_plaintext_bytes": 0.0,
            "avg_daily_user_encrypted_bytes": 0.0,
            "daily_bytes": {},
        }

    start_ts_utc = datetime(effective_start.year, effective_start.month, effective_start.day, tzinfo=timezone.utc)
    end_exclusive_utc = datetime(target_d.year, target_d.month, target_d.day, tzinfo=timezone.utc)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                (al.timestamp AT TIME ZONE 'UTC')::date AS utc_date,
                COALESCE(SUM(al.bytes_served), 0)::bigint AS day_bytes,
                COALESCE(SUM(i.size_bytes), 0)::bigint AS day_plaintext_bytes,
                COALESCE(SUM(i.encrypted_size_bytes), 0)::bigint AS day_encrypted_bytes,
                COUNT(*)::bigint AS day_requests
            FROM access_log al
            JOIN images i
              ON i.chain_id = al.chain_id
             AND i.deployment_id = al.deployment_id
             AND i.registry_address = al.registry_address
             AND i.image_id = al.image_id
            WHERE al.chain_id = %s
              AND al.deployment_id = %s
              AND al.registry_address = %s
              AND al.request_type = 'user'
              AND al.status = 'success'
              AND al.timestamp >= %s
              AND al.timestamp < %s
            GROUP BY (al.timestamp AT TIME ZONE 'UTC')::date
            ORDER BY utc_date ASC
            """,
            (cid_num, dep, reg, start_ts_utc, end_exclusive_utc),
        )
        rows = cur.fetchall()

    observed_days = (target_d - effective_start).days
    raw_by_day = {row["utc_date"]: int(row["day_bytes"]) for row in rows}
    daily_bytes = {
        effective_start + timedelta(days=offset): raw_by_day.get(effective_start + timedelta(days=offset), 0)
        for offset in range(observed_days)
    }
    total_bytes = sum(daily_bytes.values())
    total_plaintext_bytes = sum(int(row["day_plaintext_bytes"]) for row in rows)
    total_encrypted_bytes = sum(int(row["day_encrypted_bytes"]) for row in rows)
    total_requests = sum(int(row["day_requests"]) for row in rows)
    active_traffic_days = sum(1 for v in daily_bytes.values() if v > 0)

    avg_daily_bytes = (total_bytes / observed_days) if observed_days > 0 else 0.0
    avg_daily_plaintext_bytes = (total_plaintext_bytes / observed_days) if observed_days > 0 else 0.0
    avg_daily_encrypted_bytes = (total_encrypted_bytes / observed_days) if observed_days > 0 else 0.0

    return {
        "start_date": start_d,
        "effective_start_date": effective_start,
        "end_date_exclusive": target_d,
        "lookback_days": lookback_days,
        "observed_days": observed_days,
        "active_traffic_days": active_traffic_days,
        "total_user_bytes": total_bytes,
        "total_user_plaintext_bytes": total_plaintext_bytes,
        "total_user_encrypted_bytes": total_encrypted_bytes,
        "total_user_requests": total_requests,
        "avg_daily_user_bytes": avg_daily_bytes,
        "avg_daily_user_plaintext_bytes": avg_daily_plaintext_bytes,
        "avg_daily_user_encrypted_bytes": avg_daily_encrypted_bytes,
        "daily_bytes": daily_bytes,
    }


def _first_full_utc_observation_date(registered_at_utc: datetime) -> tuple[date, date | None]:
    """Return (first_full_observed_date, partial_registration_date).

    A registration occurring after 00:00:00.000000 UTC observes only a fraction of that
    calendar day; the first full 24h UTC observation day is therefore registered_date + 1.
    """
    reg_date = registered_at_utc.date()
    is_exact_midnight = (
        registered_at_utc.hour == 0
        and registered_at_utc.minute == 0
        and registered_at_utc.second == 0
        and registered_at_utc.microsecond == 0
    )
    if is_exact_midnight:
        return reg_date, None
    return reg_date + timedelta(days=1), reg_date


def build_live_ml_features(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    image_id: int,
    forecast_date: date,
    now: datetime | None = None,
    history_start_date: date | None = None,
) -> dict[str, Any]:
    """Construct the 5 completed-day UTC ML features for forecast_date d from access_log.

    Temporal invariants:
    - forecast_date must satisfy forecast_date <= now_utc.date(), guaranteeing day d - 1
      is a completed UTC day (incomplete days are strictly forbidden for live forecasts).
    - A mid-day registration day (registered_at after 00:00:00Z) is treated as a partial
      day, NOT a full 24h observation day; full observations start on registered_date + 1.
    - history_start_date cannot precede first_full_observed_date (prevents fabricating
      zero-demand history before the image existed).
    - Observed full days with zero accesses yield count 0; unobserved days yield None
      in daily_counts and trigger is_cold_start = True (feature_source='live_runtime_cold_start').
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    img_id = normalize_uint256(image_id, "image_id")
    target_date = ensure_utc_date(forecast_date, "forecast_date")
    now_utc = _utc_now(now)

    if target_date > now_utc.date():
        raise QueryValidationError(
            f"Cannot build live ML features for future forecast_date {target_date.isoformat()} "
            f"at UTC time {now_utc.isoformat()}: day {(target_date - timedelta(days=1)).isoformat()} "
            "is not yet completed in UTC."
        )

    image_row = get_image(
        conn,
        chain_id=cid_num,
        deployment_id=dep,
        registry_address=reg,
        image_id=img_id,
    )
    if image_row is None:
        raise LookupError(f"Image {img_id} not found in deployment scope")

    registered_at_utc = ensure_utc_datetime(image_row["registered_at"], "registered_at")
    registered_utc_date = registered_at_utc.date()
    first_full_observed_date, partial_registration_date = _first_full_utc_observation_date(registered_at_utc)

    if history_start_date is not None:
        requested_start = ensure_utc_date(history_start_date, "history_start_date")
        if requested_start < first_full_observed_date:
            raise QueryValidationError(
                f"history_start_date ({requested_start.isoformat()}) cannot precede "
                f"first_full_observed_date ({first_full_observed_date.isoformat()}) after image registration."
            )
        effective_history_start = requested_start
    else:
        effective_history_start = first_full_observed_date

    window_start = target_date - timedelta(days=7)
    window_end = target_date - timedelta(days=1)
    raw_counts = get_daily_user_demand(
        conn,
        chain_id=cid_num,
        deployment_id=dep,
        registry_address=reg,
        image_id=img_id,
        start_date=window_start,
        end_date=window_end,
    )

    window_dates = [target_date - timedelta(days=offset) for offset in range(7, 0, -1)]
    daily_counts: dict[str, int | None] = {}
    missing_history_dates: list[str] = []
    observed_values: list[int] = []

    for day in window_dates:
        if day < effective_history_start:
            daily_counts[day.isoformat()] = None
            missing_history_dates.append(day.isoformat())
        else:
            count = raw_counts.get(day, 0)
            daily_counts[day.isoformat()] = count
            observed_values.append(count)

    available_history_days = len(observed_values)
    has_full_7d_history = available_history_days == 7
    is_cold_start = not has_full_7d_history
    feature_source = "live_runtime" if has_full_7d_history else "live_runtime_cold_start"

    def _lag_value(offset_days: int) -> int:
        day_key = (target_date - timedelta(days=offset_days)).isoformat()
        val = daily_counts[day_key]
        return 0 if val is None else val

    lag1 = _lag_value(1)
    lag2 = _lag_value(2)
    lag7 = _lag_value(7)
    # Full-history mean over 7 completed days; under cold-start (available_history_days < 7),
    # missing days default to 0 strictly to form a valid 5-feature vector and are flagged via
    # is_cold_start=True, feature_source='live_runtime_cold_start', and missing_history_dates.
    mean7 = sum(0 if v is None else v for v in daily_counts.values()) / 7.0

    return {
        "forecast_date": target_date,
        "evaluated_at_utc": now_utc,
        "registered_utc_date": registered_utc_date,
        "partial_registration_date": partial_registration_date,
        "first_full_observed_date": first_full_observed_date,
        "history_start_date": effective_history_start,
        "available_history_days": available_history_days,
        "has_full_7d_history": has_full_7d_history,
        "is_cold_start": is_cold_start,
        "feature_source": feature_source,
        "missing_history_dates": missing_history_dates,
        "daily_counts": daily_counts,
        "features": {
            "lag1": lag1,
            "lag2": lag2,
            "lag7": lag7,
            "mean7": mean7,
            "weekday": target_date.weekday(),
        },
    }


# ---------------------------------------------------------------------------
# 5. ml_forecasts
# ---------------------------------------------------------------------------


def save_ml_forecast(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    image_id: int,
    model_sha256: str,
    forecast_date: date,
    period_start: datetime,
    period_end: datetime,
    mode: str,
    feature_source: str,
    features: Mapping[str, Any],
    raw_prediction: float,
    predicted_count: float,
    interval_low: float,
    interval_high: float,
    shap_values: Sequence[Mapping[str, Any]],
    base_value: float,
    nominal_coverage: float = 0.80,
    clipped_to_zero: bool = False,
    dataset_image_id: int | None = None,
    should_cache: bool | None = None,
) -> dict[str, Any]:
    """Persist an unrounded DemandForecaster output with full mathematical integrity checks.

    Reuses ml.inference.validate_feature_record for the 5-feature contract, verifies exact
    UTC day boundaries, clipping invariant, interval containment, and SHAP additivity.
    should_cache defaults to None (undecided) until Cache Planner explicitly sets True/False.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    img_id = normalize_uint256(image_id, "image_id")
    model_hash = normalize_sha256_hex(model_sha256, "model_sha256")
    f_date = ensure_utc_date(forecast_date, "forecast_date")
    p_start = ensure_utc_datetime(period_start, "period_start")
    p_end = ensure_utc_datetime(period_end, "period_end")

    expected_start = datetime(f_date.year, f_date.month, f_date.day, tzinfo=timezone.utc)
    expected_end = expected_start + timedelta(days=1)
    if p_start != expected_start or p_end != expected_end:
        raise QueryValidationError(
            f"period_start/period_end must match exact UTC day bounds for {f_date.isoformat()} "
            f"([{expected_start.isoformat()}, {expected_end.isoformat()}))"
        )

    try:
        validated_features = validate_feature_record(features)
    except FeatureValidationError as exc:
        raise QueryValidationError(f"Invalid ML features: {exc}") from exc

    raw_pred = _validate_finite_float(raw_prediction, "raw_prediction")
    pred_cnt = _validate_finite_float(predicted_count, "predicted_count", allow_negative=False)
    expected_clipped = raw_pred < 0.0
    expected_pred = 0.0 if expected_clipped else raw_pred
    if bool(clipped_to_zero) != expected_clipped or pred_cnt != expected_pred:
        raise QueryValidationError(
            "Inconsistent predicted_count/clipped_to_zero relative to raw_prediction "
            f"(expected predicted_count={expected_pred}, clipped_to_zero={expected_clipped})"
        )

    low = _validate_finite_float(interval_low, "interval_low", allow_negative=False)
    high = _validate_finite_float(interval_high, "interval_high", allow_negative=False)
    if not (low <= pred_cnt <= high):
        raise QueryValidationError(
            f"Forecast interval [{low}, {high}] must satisfy interval_low <= predicted_count ({pred_cnt}) <= interval_high"
        )

    nom_cov = _validate_finite_float(nominal_coverage, "nominal_coverage", allow_negative=False)
    if not (0.0 < nom_cov < 1.0):
        raise QueryValidationError("nominal_coverage must be in (0, 1)")
    b_val = _validate_finite_float(base_value, "base_value")

    validated_shap = _validate_shap_contributions(
        shap_values,
        base_value=b_val,
        raw_prediction=raw_pred,
    )

    if should_cache is not None and not isinstance(should_cache, bool):
        raise QueryValidationError("should_cache must be None or bool")

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ml_forecasts (
                chain_id, deployment_id, registry_address, image_id, model_sha256,
                forecast_date, period_start, period_end, mode, feature_source,
                dataset_image_id, features_json, raw_prediction, predicted_count,
                interval_low, interval_high, nominal_coverage, clipped_to_zero,
                shap_values_json, base_value, should_cache
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s
            )
            RETURNING *
            """,
            (
                cid_num,
                dep,
                reg,
                img_id,
                model_hash,
                f_date,
                p_start,
                p_end,
                mode,
                feature_source,
                dataset_image_id,
                Jsonb(validated_features),
                raw_pred,
                pred_cnt,
                low,
                high,
                nom_cov,
                expected_clipped,
                Jsonb(validated_shap),
                b_val,
                should_cache,
            ),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def get_ml_forecast(
    conn: psycopg.Connection,
    *,
    forecast_id: int,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
) -> dict[str, Any] | None:
    """Fetch a single ML forecast strictly inside its deployment scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM ml_forecasts
            WHERE forecast_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
            """,
            (forecast_id, cid_num, dep, reg),
        )
        return _normalize_row(cur.fetchone())


def list_ml_forecasts(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    mode: str | None = None,
    image_id: int | None = None,
    forecast_date: date | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List ML forecasts filtered by scope, optional mode ('live_runtime'/'synthetic_demo'), image, or date."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    img_id = normalize_uint256(image_id, "image_id") if image_id is not None else None
    f_date = ensure_utc_date(forecast_date, "forecast_date") if forecast_date is not None else None

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM ml_forecasts
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND (%s::text IS NULL OR mode = %s)
              AND (%s::numeric IS NULL OR image_id = %s)
              AND (%s::date IS NULL OR forecast_date = %s)
            ORDER BY forecast_date DESC, created_at DESC, forecast_id DESC
            LIMIT %s
            """,
            (cid_num, dep, reg, mode, mode, img_id, img_id, f_date, f_date, limit),
        )
        return _normalize_rows(cur.fetchall())


def update_ml_forecast_should_cache(
    conn: psycopg.Connection,
    *,
    forecast_id: int,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    should_cache: bool,
) -> dict[str, Any] | None:
    """Explicitly record the Cache Planner should_cache decision (True/False) on a forecast.

    Refuses with StateTransitionError to silently mutate ``should_cache`` on a forecast row
    already referenced by an ``oracle_jobs`` publication job.
    """
    if not isinstance(should_cache, bool):
        raise QueryValidationError("should_cache must be a bool")
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM ml_forecasts
            WHERE forecast_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
            FOR UPDATE
            """,
            (forecast_id, cid_num, dep, reg),
        )
        existing = _normalize_row(cur.fetchone())
        if existing is None:
            return None

        cur.execute(
            """
            SELECT job_id
            FROM oracle_jobs
            WHERE chain_id = %s
              AND deployment_id = %s
              AND forecast_id = %s
            LIMIT 1
            """,
            (cid_num, dep, forecast_id),
        )
        linked_job = cur.fetchone()
        if linked_job is not None:
            if existing["should_cache"] == should_cache:
                return existing
            raise StateTransitionError(
                f"Cannot mutate should_cache on forecast #{forecast_id} from {existing['should_cache']} "
                f"to {should_cache}: already referenced by immutable oracle job #{linked_job['job_id']}"
            )

        cur.execute(
            """
            UPDATE ml_forecasts
            SET should_cache = %s
            WHERE forecast_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
            RETURNING *
            """,
            (should_cache, forecast_id, cid_num, dep, reg),
        )
        return _normalize_row(cur.fetchone())


def get_daily_prefetch_budget_usage(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    mode: str,
    forecast_date: date,
) -> dict[str, Any]:
    """Sum conservative prefetch budget already consumed in cache_plans for (scope, mode, date)."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    if mode not in _ALLOWED_PLAN_MODES:
        raise QueryValidationError(f"mode must be one of {sorted(_ALLOWED_PLAN_MODES)}")
    f_date = ensure_utc_date(forecast_date, "forecast_date")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT plan_id, prefetch_budget_bytes, status, fallback_mode, items_json
            FROM cache_plans
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND mode = %s
              AND forecast_date = %s
              AND fallback_mode = FALSE
            ORDER BY created_at ASC, plan_id ASC
            """,
            (cid_num, dep, reg, mode, f_date),
        )
        rows = cur.fetchall()

    consumed_bytes = 0
    for row in rows:
        items = row.get("items_json") or []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            charged = item.get("budget_charged_bytes")
            if charged is None:
                charged = item.get("bytes_transferred", 0)
            consumed_bytes += max(0, int(charged))

    return {
        "consumed_bytes": consumed_bytes,
        "plan_count": len(rows),
    }


def get_plan_item_for_forecast(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    forecast_id: int,
) -> dict[str, Any] | None:
    """Return the latest cache_plans.items_json entry referencing forecast_id within scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT items_json
            FROM cache_plans
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND fallback_mode = FALSE
            ORDER BY created_at DESC, plan_id DESC
            LIMIT 200
            """,
            (cid_num, dep, reg),
        )
        rows = cur.fetchall()

    for row in rows:
        items = row.get("items_json") or []
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, Mapping) and item.get("forecast_id") == int(forecast_id):
                return dict(item)
    return None


# ---------------------------------------------------------------------------
# 6. cache_plans
# ---------------------------------------------------------------------------


def save_cache_plan(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    forecast_date: date,
    capacity_bytes: int,
    prefetch_budget_bytes: int,
    status: str,
    items: Sequence[Mapping[str, Any]],
    mode: str = "live_runtime",
    model_sha256: str | None = None,
    fallback_mode: bool = False,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    """Persist a Cache Planner execution plan scoped by deployment and mode (live vs demo)."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    if mode not in _ALLOWED_PLAN_MODES:
        raise QueryValidationError(f"mode must be one of {sorted(_ALLOWED_PLAN_MODES)}")
    f_date = ensure_utc_date(forecast_date, "forecast_date")
    model_hash = normalize_sha256_hex(model_sha256, "model_sha256") if model_sha256 is not None else None

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO cache_plans (
                chain_id, deployment_id, registry_address, mode, model_sha256, forecast_date,
                capacity_bytes, prefetch_budget_bytes, status, fallback_mode,
                fallback_reason, items_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                cid_num,
                dep,
                reg,
                mode,
                model_hash,
                f_date,
                capacity_bytes,
                prefetch_budget_bytes,
                status,
                bool(fallback_mode),
                fallback_reason,
                Jsonb([dict(item) for item in items]),
            ),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def get_latest_cache_plan(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    mode: str = "live_runtime",
    forecast_date: date | None = None,
) -> dict[str, Any] | None:
    """Return the most recent cache plan for a deployment scope and explicit mode."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    if mode not in _ALLOWED_PLAN_MODES:
        raise QueryValidationError(f"mode must be one of {sorted(_ALLOWED_PLAN_MODES)}")
    f_date = ensure_utc_date(forecast_date, "forecast_date") if forecast_date is not None else None

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM cache_plans
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND mode = %s
              AND (%s::date IS NULL OR forecast_date = %s)
            ORDER BY created_at DESC, plan_id DESC
            LIMIT 1
            """,
            (cid_num, dep, reg, mode, f_date, f_date),
        )
        return _normalize_row(cur.fetchone())


def list_cache_plans(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    mode: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List recent cache plans within the deployment scope (optionally filtered by mode)."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    if mode is not None and mode not in _ALLOWED_PLAN_MODES:
        raise QueryValidationError(f"mode must be one of {sorted(_ALLOWED_PLAN_MODES)}")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM cache_plans
            WHERE chain_id = %s
              AND deployment_id = %s
              AND registry_address = %s
              AND (%s::text IS NULL OR mode = %s)
            ORDER BY created_at DESC, plan_id DESC
            LIMIT %s
            """,
            (cid_num, dep, reg, mode, mode, limit),
        )
        return _normalize_rows(cur.fetchall())


# ---------------------------------------------------------------------------
# 7. oracle_jobs (single active worker per deployment with lease fencing)
# ---------------------------------------------------------------------------


def compute_oracle_idempotency_key(
    *,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    image_id: int,
    model_sha256: str,
    period_start: datetime,
    period_end: datetime,
    input_data_hash: str,
) -> str:
    """Compute canonical 64-hex SHA-256 idempotency key for an oracle publication job."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    img_id = normalize_uint256(image_id, "image_id")
    m_hash = normalize_sha256_hex(model_sha256, "model_sha256")
    in_hash = normalize_sha256_hex(input_data_hash, "input_data_hash")
    p_start = int(ensure_utc_datetime(period_start, "period_start").timestamp())
    p_end = int(ensure_utc_datetime(period_end, "period_end").timestamp())
    payload = f"{cid_num}|{dep}|{audit_reg}|{img_id}|{m_hash}|{p_start}|{p_end}|{in_hash}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def enqueue_oracle_job(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    forecast_id: int,
    image_id: int,
    model_sha256: str,
    input_data_hash: str,
    idempotency_key: str | None = None,
    max_attempts: int = 5,
    report_hash: str | None = None,
    input_path: str | None = None,
    report_path: str | None = None,
) -> dict[str, Any]:
    """Idempotently enqueue an oracle publication job with canonical key verification.

    Derives and verifies idempotency_key from the persisted ml_forecasts row and scope so
    duplicate keys can never silently match mismatched job parameters. Optional pre-committed
    immutable artifact fields (report_hash, input_path, report_path) are stored atomically
    on the initial pending row and verified on idempotent collisions.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    img_id = normalize_uint256(image_id, "image_id")
    m_hash = normalize_sha256_hex(model_sha256, "model_sha256")
    in_hash = normalize_sha256_hex(input_data_hash, "input_data_hash")
    r_hash = normalize_sha256_hex(report_hash, "report_hash") if report_hash is not None else None
    if input_path is not None and (not isinstance(input_path, str) or not (1 <= len(input_path.strip()) <= 512)):
        raise QueryValidationError("input_path must be 1..512 non-blank characters")
    if report_path is not None and (not isinstance(report_path, str) or not (1 <= len(report_path.strip()) <= 512)):
        raise QueryValidationError("report_path must be 1..512 non-blank characters")
    in_path_val = input_path.strip() if input_path is not None else None
    rep_path_val = report_path.strip() if report_path is not None else None

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT forecast_id, chain_id, deployment_id, image_id, model_sha256, period_start, period_end
            FROM ml_forecasts
            WHERE forecast_id = %s
            """,
            (forecast_id,),
        )
        fc = _normalize_row(cur.fetchone())
        if fc is None:
            raise QueryValidationError(f"Referenced ml_forecasts row {forecast_id} does not exist")
        if (
            fc["chain_id"] != cid_num
            or fc["deployment_id"] != dep
            or fc["image_id"] != img_id
            or fc["model_sha256"] != m_hash
        ):
            raise QueryValidationError(
                "Oracle job scope/image_id/model_sha256 does not match referenced ml_forecasts row"
            )

        canonical_key = compute_oracle_idempotency_key(
            chain_id=cid_num,
            deployment_id=dep,
            audit_registry_address=audit_reg,
            image_id=img_id,
            model_sha256=m_hash,
            period_start=fc["period_start"],
            period_end=fc["period_end"],
            input_data_hash=in_hash,
        )
        if idempotency_key is not None:
            provided_key = normalize_sha256_hex(idempotency_key, "idempotency_key")
            if provided_key != canonical_key:
                raise QueryValidationError(
                    "Provided idempotency_key does not match canonical SHA-256 key for verified forecast"
                )
        idem = canonical_key

        cur.execute(
            """
            INSERT INTO oracle_jobs (
                chain_id, deployment_id, audit_registry_address, idempotency_key,
                forecast_id, image_id, model_sha256, input_data_hash,
                report_hash, input_path, report_path, max_attempts
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING *
            """,
            (
                cid_num,
                dep,
                audit_reg,
                idem,
                forecast_id,
                img_id,
                m_hash,
                in_hash,
                r_hash,
                in_path_val,
                rep_path_val,
                max_attempts,
            ),
        )
        inserted = _normalize_row(cur.fetchone())
        if inserted is not None:
            return {"job": inserted, "created": True}

        cur.execute("SELECT * FROM oracle_jobs WHERE idempotency_key = %s", (idem,))
        existing = _normalize_row(cur.fetchone())
        assert existing is not None
        if (
            existing["chain_id"] != cid_num
            or existing["deployment_id"] != dep
            or existing["audit_registry_address"] != audit_reg
            or existing["forecast_id"] != forecast_id
            or existing["image_id"] != img_id
            or existing["model_sha256"] != m_hash
            or existing["input_data_hash"] != in_hash
        ):
            raise StateTransitionError("Idempotency key collision across mismatched job parameters")
        if r_hash is not None and existing["report_hash"] is not None and existing["report_hash"] != r_hash:
            raise StateTransitionError(
                f"Existing oracle job {existing['job_id']} already has immutable report_hash "
                f"{existing['report_hash']} (conflicts with requested {r_hash})"
            )
        return {"job": existing, "created": False}


def get_oracle_job(
    conn: psycopg.Connection,
    *,
    job_id: int,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
) -> dict[str, Any] | None:
    """Fetch a single oracle job strictly within its audit registry deployment scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM oracle_jobs
            WHERE job_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND audit_registry_address = %s
            """,
            (job_id, cid_num, dep, audit_reg),
        )
        return _normalize_row(cur.fetchone())


def claim_next_oracle_job(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    worker_id: str,
    lease_seconds: int = 300,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Atomically claim one eligible oracle job with FOR UPDATE SKIP LOCKED + lease_token.

    Priority order:
    1. 'submitted' jobs first (reconcile in-flight txs before allocating new nonces;
       always claimable even when attempts == max_attempts).
    2. 'prepared' jobs next (attempts < max_attempts).
    3. 'pending' jobs last (attempts < max_attempts).
    Taking over an expired lease issues a fresh lease_token, fencing out any stale prior worker.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    if not isinstance(worker_id, str) or not (1 <= len(worker_id.strip()) <= 128):
        raise QueryValidationError("worker_id must be 1..128 non-blank characters")
    if lease_seconds <= 0:
        raise QueryValidationError("lease_seconds must be > 0")
    ts = _utc_now(now)
    stale_before = ts - timedelta(seconds=lease_seconds)
    new_token = secrets.token_hex(16)

    with conn.cursor() as cur:
        cur.execute(
            """
            WITH next_job AS (
                SELECT job_id
                FROM oracle_jobs
                WHERE chain_id = %s
                  AND deployment_id = %s
                  AND audit_registry_address = %s
                  AND (
                      (status IN ('pending', 'prepared') AND attempts < max_attempts)
                      OR status = 'submitted'
                  )
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                  AND (claimed_at IS NULL OR claimed_at < %s)
                ORDER BY
                    CASE status
                        WHEN 'submitted' THEN 0
                        WHEN 'prepared' THEN 1
                        ELSE 2
                    END ASC,
                    created_at ASC,
                    job_id ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE oracle_jobs AS j
            SET claimed_by = %s,
                lease_token = %s,
                claimed_at = %s,
                updated_at = %s
            FROM next_job
            WHERE j.job_id = next_job.job_id
            RETURNING j.*
            """,
            (cid_num, dep, audit_reg, ts, stale_before, worker_id.strip(), new_token, ts, ts),
        )
        return _normalize_row(cur.fetchone())


def claim_oracle_job_by_id(
    conn: psycopg.Connection,
    *,
    job_id: int,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    worker_id: str,
    lease_seconds: int = 300,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Atomically claim one specific eligible oracle job by job_id within its deployment scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    if not isinstance(worker_id, str) or not (1 <= len(worker_id.strip()) <= 128):
        raise QueryValidationError("worker_id must be 1..128 non-blank characters")
    if lease_seconds <= 0:
        raise QueryValidationError("lease_seconds must be > 0")
    ts = _utc_now(now)
    stale_before = ts - timedelta(seconds=lease_seconds)
    new_token = secrets.token_hex(16)

    with conn.cursor() as cur:
        cur.execute(
            """
            WITH target_job AS (
                SELECT job_id
                FROM oracle_jobs
                WHERE job_id = %s
                  AND chain_id = %s
                  AND deployment_id = %s
                  AND audit_registry_address = %s
                  AND (
                      (status IN ('pending', 'prepared') AND attempts < max_attempts)
                      OR status = 'submitted'
                  )
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                  AND (claimed_at IS NULL OR claimed_at < %s)
                FOR UPDATE SKIP LOCKED
            )
            UPDATE oracle_jobs AS j
            SET claimed_by = %s,
                lease_token = %s,
                claimed_at = %s,
                updated_at = %s
            FROM target_job
            WHERE j.job_id = target_job.job_id
            RETURNING j.*
            """,
            (job_id, cid_num, dep, audit_reg, ts, stale_before, worker_id.strip(), new_token, ts, ts),
        )
        return _normalize_row(cur.fetchone())


def mark_oracle_job_prepared(
    conn: psycopg.Connection,
    *,
    job_id: int,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    worker_id: str,
    lease_token: str,
    report_hash: str,
    input_path: str,
    report_path: str,
    report_uri: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Transition leased oracle job pending -> prepared with immutable report paths, hash, and CID."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    w_id, token = _normalize_worker_lease(worker_id, lease_token)
    r_hash = normalize_sha256_hex(report_hash, "report_hash")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE oracle_jobs
            SET status = 'prepared',
                report_hash = %s,
                input_path = %s,
                report_path = %s,
                report_uri = %s,
                updated_at = %s
            WHERE job_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND audit_registry_address = %s
              AND claimed_by = %s
              AND lease_token = %s
              AND claimed_at IS NOT NULL
              AND status = 'pending'
              AND (report_hash IS NULL OR report_hash = %s)
            RETURNING *
            """,
            (r_hash, input_path, report_path, report_uri, ts, job_id, cid_num, dep, audit_reg, w_id, token, r_hash),
        )
        row = _normalize_row(cur.fetchone())
    if row is None:
        raise StateTransitionError(
            f"Oracle job {job_id} cannot transition to 'prepared' "
            "(invalid status, stale lease, or mismatched pre-committed report_hash)"
        )
    return row


def mark_oracle_job_submitted(
    conn: psycopg.Connection,
    *,
    job_id: int,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    worker_id: str,
    lease_token: str,
    tx_hash: str,
    tx_nonce: int | None = None,
    signed_raw_tx_hex: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Persist tx_hash, tx_nonce, and optional signed_raw_tx_hex BEFORE RPC broadcast.

    Enforces:
    - Active lease ownership (worker_id + lease_token).
    - Immutable (tx_hash, tx_nonce, signed_raw_tx_hex) once submitted: only idempotent
      rebroadcast of the exact same signed transaction is permitted (no fee replacement).
    - Consistency between tx_hash, tx_nonce, and signed_raw_tx_hex (signed raw tx requires tx_nonce).
    - Exact single-counting of attempts (increments once on prepared -> submitted;
      idempotent rebroadcast of the exact same tx_hash does not double-count).
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    w_id, token = _normalize_worker_lease(worker_id, lease_token)
    tx_h = normalize_tx_hash(tx_hash, "tx_hash")
    nonce_val = normalize_uint64(tx_nonce, "tx_nonce") if tx_nonce is not None else None
    raw_hex = normalize_raw_tx_hex(signed_raw_tx_hex) if signed_raw_tx_hex is not None else None
    if raw_hex is not None and nonce_val is None:
        raise QueryValidationError("signed_raw_tx_hex requires an explicit tx_nonce")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM oracle_jobs
            WHERE job_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND audit_registry_address = %s
            FOR UPDATE
            """,
            (job_id, cid_num, dep, audit_reg),
        )
        existing = _normalize_row(cur.fetchone())
        if existing is None:
            raise LookupError(f"Oracle job {job_id} not found in audit registry scope")
        if (
            existing["claimed_by"] != w_id
            or existing["lease_token"] != token
            or existing["claimed_at"] is None
        ):
            raise StateTransitionError(f"Stale or unowned lease for oracle job {job_id}")

        status = existing["status"]
        if status == "prepared":
            if existing["attempts"] + 1 > existing["max_attempts"]:
                raise StateTransitionError(f"Oracle job {job_id} has exhausted max_attempts")
            cur.execute(
                """
                UPDATE oracle_jobs
                SET status = 'submitted',
                    tx_hash = %s,
                    tx_nonce = %s,
                    signed_raw_tx_hex = %s,
                    attempts = attempts + 1,
                    next_retry_at = NULL,
                    updated_at = %s
                WHERE job_id = %s
                  AND claimed_by = %s
                  AND lease_token = %s
                  AND status = 'prepared'
                RETURNING *
                """,
                (tx_h, nonce_val, raw_hex, ts, job_id, w_id, token),
            )
            row = _normalize_row(cur.fetchone())
            assert row is not None
            return row

        if status == "submitted":
            prev_nonce = existing["tx_nonce"]
            prev_hash = existing["tx_hash"]
            prev_raw = existing["signed_raw_tx_hex"]

            if prev_nonce is not None:
                if nonce_val is None or nonce_val != prev_nonce:
                    raise StateTransitionError(
                        f"Cannot change tx_nonce of submitted oracle job {job_id} "
                        f"(persisted={prev_nonce}, attempted={nonce_val})"
                    )
            elif nonce_val is not None:
                raise StateTransitionError(
                    f"Cannot attach a new tx_nonce ({nonce_val}) to an already-submitted job {job_id} without prior nonce"
                )

            if tx_h != prev_hash:
                raise StateTransitionError(
                    f"Oracle job {job_id} already has immutable submitted tx_hash {prev_hash}; "
                    f"refusing replacement with {tx_h}"
                )

            if prev_raw is not None and raw_hex is not None and raw_hex != prev_raw:
                raise StateTransitionError(
                    f"signed_raw_tx_hex conflicts with previously persisted raw tx for {tx_h}"
                )
            cur.execute(
                """
                UPDATE oracle_jobs
                SET signed_raw_tx_hex = COALESCE(signed_raw_tx_hex, %s),
                    next_retry_at = NULL,
                    updated_at = %s
                WHERE job_id = %s
                  AND claimed_by = %s
                  AND lease_token = %s
                  AND status = 'submitted'
                RETURNING *
                """,
                (raw_hex, ts, job_id, w_id, token),
            )
            row = _normalize_row(cur.fetchone())
            assert row is not None
            return row

        raise StateTransitionError(f"Oracle job {job_id} cannot transition to 'submitted' from '{status}'")


def mark_oracle_job_confirmed(
    conn: psycopg.Connection,
    *,
    job_id: int,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    worker_id: str,
    lease_token: str,
    audit_id: int,
    tx_hash: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Transition leased oracle job (prepared/submitted) -> confirmed and release lease.

    Allowed even when attempts == max_attempts so an in-flight submitted transaction can
    always be reconciled and confirmed once mined on-chain. For submitted jobs, enforces
    exact agreement with the persisted tx_hash so signed raw bytes and confirmed hash
    cannot diverge.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    w_id, token = _normalize_worker_lease(worker_id, lease_token)
    a_id = normalize_uint256(audit_id, "audit_id")
    tx_h = normalize_tx_hash(tx_hash, "tx_hash")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT status, claimed_by, lease_token, claimed_at, tx_hash, signed_raw_tx_hex
            FROM oracle_jobs
            WHERE job_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND audit_registry_address = %s
            FOR UPDATE
            """,
            (job_id, cid_num, dep, audit_reg),
        )
        existing = cur.fetchone()
        if existing is None:
            raise LookupError(f"Oracle job {job_id} not found in audit registry scope")
        if (
            existing["claimed_by"] != w_id
            or existing["lease_token"] != token
            or existing["claimed_at"] is None
        ):
            raise StateTransitionError(f"Stale or unowned lease for oracle job {job_id}")
        if existing["status"] not in {"prepared", "submitted"}:
            raise StateTransitionError(
                f"Oracle job {job_id} cannot transition to 'confirmed' from '{existing['status']}'"
            )
        if existing["status"] == "submitted" and existing["tx_hash"] is not None and existing["tx_hash"] != tx_h:
            raise StateTransitionError(
                f"Confirmed tx_hash ({tx_h}) does not match persisted submitted tx_hash ({existing['tx_hash']})"
            )

        cur.execute(
            """
            UPDATE oracle_jobs
            SET status = 'confirmed',
                audit_id = %s,
                tx_hash = %s,
                last_error = NULL,
                claimed_by = NULL,
                lease_token = NULL,
                claimed_at = NULL,
                next_retry_at = NULL,
                updated_at = %s
            WHERE job_id = %s
              AND claimed_by = %s
              AND lease_token = %s
            RETURNING *
            """,
            (a_id, tx_h, ts, job_id, w_id, token),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def record_oracle_job_retryable_error(
    conn: psycopg.Connection,
    *,
    job_id: int,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    worker_id: str,
    lease_token: str,
    error_message: str,
    next_retry_at: datetime,
    consume_attempt: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record a transient failure or deferral and release lease without prematurely failing submitted txs.

    - When consume_attempt=False (e.g., waiting for another submitted tx's nonce to clear):
      never increments attempts and never transitions to failed_permanent.
    - For pending/prepared with consume_attempt=True: increments attempts by 1 and transitions
      to failed_permanent only if attempts + 1 >= max_attempts.
    - For submitted (tx already signed/broadcast, on-chain outcome unknown): NEVER increments
      attempts again (already counted on submit) and NEVER transitions to failed_permanent;
      schedules next_retry_at for future on-chain reconciliation.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    w_id, token = _normalize_worker_lease(worker_id, lease_token)
    retry_ts = ensure_utc_datetime(next_retry_at, "next_retry_at")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE oracle_jobs
            SET attempts = CASE
                    WHEN status = 'submitted' OR NOT %s THEN attempts
                    ELSE LEAST(max_attempts, attempts + 1)
                END,
                status = CASE
                    WHEN status = 'submitted' OR NOT %s THEN status
                    WHEN attempts + 1 >= max_attempts THEN 'failed_permanent'
                    ELSE status
                END,
                last_error = %s,
                claimed_by = NULL,
                lease_token = NULL,
                claimed_at = NULL,
                next_retry_at = CASE
                    WHEN status <> 'submitted' AND %s AND attempts + 1 >= max_attempts THEN NULL
                    ELSE %s
                END,
                updated_at = %s
            WHERE job_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND audit_registry_address = %s
              AND claimed_by = %s
              AND lease_token = %s
              AND claimed_at IS NOT NULL
              AND status IN ('pending', 'prepared', 'submitted')
            RETURNING *
            """,
            (
                bool(consume_attempt),
                bool(consume_attempt),
                error_message,
                bool(consume_attempt),
                retry_ts,
                ts,
                job_id,
                cid_num,
                dep,
                audit_reg,
                w_id,
                token,
            ),
        )
        row = _normalize_row(cur.fetchone())
    if row is None:
        raise StateTransitionError(
            f"Oracle job {job_id} cannot record retryable error (invalid status or stale lease)"
        )
    return row


def mark_oracle_job_terminal(
    conn: psycopg.Connection,
    *,
    job_id: int,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    worker_id: str,
    lease_token: str,
    status: str,
    error_message: str,
    tx_outcome_confirmed_reverted: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Transition a leased oracle job to 'failed_permanent' or 'blocked_paused'.

    Blocks premature failed_permanent on a 'submitted' job unless the caller explicitly
    confirms the on-chain transaction reverted (tx_outcome_confirmed_reverted=True).
    """
    if status not in {"failed_permanent", "blocked_paused"}:
        raise QueryValidationError("status must be 'failed_permanent' or 'blocked_paused'")
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    w_id, token = _normalize_worker_lease(worker_id, lease_token)
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT status, claimed_by, lease_token, claimed_at
            FROM oracle_jobs
            WHERE job_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND audit_registry_address = %s
            FOR UPDATE
            """,
            (job_id, cid_num, dep, audit_reg),
        )
        existing = cur.fetchone()
        if existing is None:
            raise LookupError(f"Oracle job {job_id} not found in audit registry scope")
        if (
            existing["claimed_by"] != w_id
            or existing["lease_token"] != token
            or existing["claimed_at"] is None
        ):
            raise StateTransitionError(f"Stale or unowned lease for oracle job {job_id}")
        if existing["status"] not in {"pending", "prepared", "submitted"}:
            raise StateTransitionError(
                f"Oracle job {job_id} cannot transition to '{status}' from '{existing['status']}'"
            )
        if existing["status"] == "submitted" and status == "blocked_paused":
            raise StateTransitionError(
                f"Cannot move submitted oracle job {job_id} to blocked_paused; keep submitted for on-chain reconciliation"
            )
        if existing["status"] == "submitted" and status == "failed_permanent" and not tx_outcome_confirmed_reverted:
            raise StateTransitionError(
                f"Refusing premature failed_permanent on submitted oracle job {job_id} while tx outcome is unknown"
            )

        cur.execute(
            """
            UPDATE oracle_jobs
            SET status = %s,
                last_error = %s,
                claimed_by = NULL,
                lease_token = NULL,
                claimed_at = NULL,
                next_retry_at = NULL,
                updated_at = %s
            WHERE job_id = %s
              AND claimed_by = %s
              AND lease_token = %s
            RETURNING *
            """,
            (status, error_message, ts, job_id, w_id, token),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def list_recoverable_submitted_oracle_jobs(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
) -> list[dict[str, Any]]:
    """Return all 'submitted' oracle jobs requiring on-chain reconciliation after worker restart."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM oracle_jobs
            WHERE chain_id = %s
              AND deployment_id = %s
              AND audit_registry_address = %s
              AND status = 'submitted'
            ORDER BY created_at ASC, job_id ASC
            """,
            (cid_num, dep, audit_reg),
        )
        return _normalize_rows(cur.fetchall())


def requeue_paused_oracle_jobs(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    audit_registry_address: str,
    job_id: int | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Resume blocked_paused jobs after contract unpause without altering immutable report artifacts.

    Jobs that already pinned their immutable report in IPFS return to 'prepared'; jobs paused
    before IPFS pin return to 'pending'. report_hash, input_path, report_path, report_uri, and
    attempts are preserved untouched.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE oracle_jobs
            SET status = CASE
                    WHEN report_hash IS NOT NULL
                     AND input_path IS NOT NULL
                     AND report_path IS NOT NULL
                     AND report_uri IS NOT NULL
                    THEN 'prepared'
                    ELSE 'pending'
                END,
                last_error = NULL,
                next_retry_at = NULL,
                claimed_by = NULL,
                lease_token = NULL,
                claimed_at = NULL,
                updated_at = %s
            WHERE chain_id = %s
              AND deployment_id = %s
              AND audit_registry_address = %s
              AND status = 'blocked_paused'
              AND (%s::bigint IS NULL OR job_id = %s)
            RETURNING *
            """,
            (ts, cid_num, dep, audit_reg, job_id, job_id),
        )
        return _normalize_rows(cur.fetchall())


# ---------------------------------------------------------------------------
# 8 & 9. notifications and chain_sync_state (OPT-5)
# ---------------------------------------------------------------------------


def insert_notification(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    contract_address: str,
    recipient_address: str,
    event_name: str,
    contract_name: str,
    tx_hash: str,
    block_number: int,
    log_index: int,
    payload: Mapping[str, Any],
    image_id: int | None = None,
    audit_id: int | None = None,
) -> dict[str, Any]:
    """Idempotently store a contract-event notification for one recipient."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    c_addr = normalize_eth_address(contract_address, "contract_address")
    recipient = normalize_eth_address(recipient_address, "recipient_address")
    tx_h = normalize_tx_hash(tx_hash, "tx_hash")
    blk = normalize_uint64(block_number, "block_number")
    img_id = normalize_uint256(image_id, "image_id") if image_id is not None else None
    a_id = normalize_uint256(audit_id, "audit_id") if audit_id is not None else None

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO notifications (
                chain_id, deployment_id, contract_address, recipient_address,
                event_name, contract_name, image_id, audit_id,
                tx_hash, block_number, log_index, payload_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (chain_id, deployment_id, contract_address, tx_hash, log_index, recipient_address)
                DO NOTHING
            RETURNING *
            """,
            (
                cid_num,
                dep,
                c_addr,
                recipient,
                event_name,
                contract_name,
                img_id,
                a_id,
                tx_h,
                blk,
                log_index,
                Jsonb(dict(payload)),
            ),
        )
        inserted = _normalize_row(cur.fetchone())
        if inserted is not None:
            return {"notification": inserted, "created": True}

        cur.execute(
            """
            SELECT *
            FROM notifications
            WHERE chain_id = %s
              AND deployment_id = %s
              AND contract_address = %s
              AND tx_hash = %s
              AND log_index = %s
              AND recipient_address = %s
            """,
            (cid_num, dep, c_addr, tx_h, log_index, recipient),
        )
        existing = _normalize_row(cur.fetchone())
        assert existing is not None
        return {"notification": existing, "created": False}


def list_notifications(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    recipient_address: str,
    unread_only: bool = False,
    contract_address: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List notifications for a recipient within (chain_id, deployment_id) and optional contract."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    recipient = normalize_eth_address(recipient_address, "recipient_address")
    c_addr = normalize_eth_address(contract_address, "contract_address") if contract_address is not None else None

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM notifications
            WHERE chain_id = %s
              AND deployment_id = %s
              AND recipient_address = %s
              AND (%s::boolean = FALSE OR is_read = FALSE)
              AND (%s::text IS NULL OR contract_address = %s)
            ORDER BY created_at DESC, notification_id DESC
            LIMIT %s OFFSET %s
            """,
            (cid_num, dep, recipient, bool(unread_only), c_addr, c_addr, limit, offset),
        )
        return _normalize_rows(cur.fetchall())


def count_unread_notifications(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    recipient_address: str,
) -> int:
    """Count unread notifications for a recipient strictly within the deployment scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    recipient = normalize_eth_address(recipient_address, "recipient_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*) AS unread
            FROM notifications
            WHERE chain_id = %s
              AND deployment_id = %s
              AND recipient_address = %s
              AND is_read = FALSE
            """,
            (cid_num, dep, recipient),
        )
        row = cur.fetchone()
    return int(row["unread"]) if row is not None else 0


def mark_notification_read(
    conn: psycopg.Connection,
    *,
    notification_id: int,
    chain_id: int,
    deployment_id: str,
    recipient_address: str,
) -> dict[str, Any] | None:
    """Mark one notification as read for its exact recipient and deployment scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    recipient = normalize_eth_address(recipient_address, "recipient_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE notifications
            SET is_read = TRUE
            WHERE notification_id = %s
              AND chain_id = %s
              AND deployment_id = %s
              AND recipient_address = %s
            RETURNING *
            """,
            (notification_id, cid_num, dep, recipient),
        )
        return _normalize_row(cur.fetchone())


def mark_all_notifications_read(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    recipient_address: str,
) -> int:
    """Mark all unread notifications as read for a recipient within the deployment scope."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    recipient = normalize_eth_address(recipient_address, "recipient_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE notifications
            SET is_read = TRUE
            WHERE chain_id = %s
              AND deployment_id = %s
              AND recipient_address = %s
              AND is_read = FALSE
            """,
            (cid_num, dep, recipient),
        )
        return cur.rowcount


def upsert_chain_sync_state(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    contract_address: str,
    last_synced_block: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Monotonically advance the Event Indexer block checkpoint for a contract deployment."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    c_addr = normalize_eth_address(contract_address, "contract_address")
    blk = normalize_uint64(last_synced_block, "last_synced_block")
    ts = _utc_now(now)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO chain_sync_state (chain_id, deployment_id, contract_address, last_synced_block, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (chain_id, deployment_id, contract_address)
            DO UPDATE SET
                last_synced_block = GREATEST(chain_sync_state.last_synced_block, EXCLUDED.last_synced_block),
                updated_at = EXCLUDED.updated_at
            RETURNING *
            """,
            (cid_num, dep, c_addr, blk, ts),
        )
        row = _normalize_row(cur.fetchone())
    assert row is not None
    return row


def get_chain_sync_state(
    conn: psycopg.Connection,
    *,
    chain_id: int,
    deployment_id: str,
    contract_address: str,
) -> dict[str, Any] | None:
    """Fetch the latest synced block checkpoint for a contract deployment."""
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    c_addr = normalize_eth_address(contract_address, "contract_address")

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM chain_sync_state
            WHERE chain_id = %s
              AND deployment_id = %s
              AND contract_address = %s
            """,
            (cid_num, dep, c_addr),
        )
        return _normalize_row(cur.fetchone())
