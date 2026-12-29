"""Non-custodial image catalog, upload (prepare/confirm), fail-closed download, and integrity API (LAB3-09B).

Security & reliability invariants (docs/lab3/specification.md §7.2–7.3):
- Strictly reuses backend/crypto_storage.py, backend/ipfs_client.py, backend/blockchain_client.py,
  backend/cache/ram_cache.py, and backend/db/queries.py without parallel implementations.
- PostgreSQL is NEVER treated as the source of truth for on-chain access, ownership, or status.
- Upload prepare validates real JPEG/PNG/WebP via Pillow with bounded 10 MiB streaming reads and
  decompression-bomb pixel caps; plaintext images are never written to disk; AES keys never leave disk.
- Upload confirm independently verifies chainId, receipt.status==1, tx.from, tx.to, ImageRegistered
  from the exact ImageRegistry contract, and getImage(imageId) before crash-safe two-phase finalization.
- Staging keys are NEVER blindly deleted on TTL expiry; recovery works after confirmed on-chain tx.
- Download and verify-integrity enforce fail-closed AccessPayment.hasAccess BEFORE reading RAM cache.
- verify-integrity does NOT pollute access_log user demand telemetry used for ML features.
"""

from __future__ import annotations

import hmac
import io
import logging
import os
import re
import secrets
import threading
import time
import warnings
from weakref import WeakValueDictionary
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from PIL import Image, UnidentifiedImageError
from web3 import Web3
from web3.exceptions import TransactionNotFound

from backend.api.auth import AuthenticatedPrincipal
from backend.api.config import ApiConfig
from backend.api.schemas import (
    VALIDATION_ERROR_DOC,
    ConfirmUploadRequest,
    ConfirmUploadResponse,
    ErrorResponse,
    ImageListResponse,
    ImageMetadataResponse,
    JS_SAFE_INTEGER,
    PrepareUploadResponse,
    SaleTermsResponse,
    VerifyIntegrityResponse,
)
from backend.blockchain_client import (
    BlockchainError,
    DeploymentContext,
    check_access,
    get_image_record,
    get_sale_terms,
)
from backend.cache.ram_cache import CacheKey, SizeMismatchError, retrieve_image_with_cache
from backend.crypto_storage import (
    KEY_SIZE,
    decrypt_image,
    encrypt_image,
    load_cold_copy,
    load_key,
    save_cold_copy,
    sha256_bytes,
    verify_sha256,
)
from backend.db import (
    QueryValidationError,
    StateTransitionError,
    begin_confirm_pending_upload,
    create_pending_upload,
    finalize_pending_upload_and_upsert_image,
    get_connection,
    get_image,
    get_pending_upload,
    list_images,
    list_recoverable_pending_uploads,
    record_access_log,
)
from backend.db.queries import UINT256_MAX, normalize_eth_address, normalize_tx_hash
from backend.image_flow import AccessDeniedError, IntegrityMismatchError, StorageVerificationError
from backend.ipfs_client import IpfsError

LOGGER = logging.getLogger("hybrid_storage.api.images")

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB (specification.md §7.3)
MAX_MULTIPART_OVERHEAD_BYTES = 256 * 1024  # 256 KiB multipart boundary + form fields overhead
UPLOAD_READ_CHUNK_BYTES = 64 * 1024  # 64 KiB bounded chunk size
MAX_IMAGE_PIXELS = 25_000_000  # 25 MP decompression-bomb guard (Z-07)
PENDING_UPLOAD_TTL_SECONDS = 30 * 60  # 30 minutes (specification.md §7.3)
IMAGE_STATUS_ACTIVE = 1
IMAGE_STATUS_SUSPENDED = 2

ALLOWED_PILLOW_FORMATS: dict[str, str] = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}

_SAFE_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_SAFE_CID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CONFIRM_LOCKS_GUARD = threading.Lock()
_CONFIRM_LOCKS: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()


class UploadBodyLimitMiddleware:
    """Pure ASGI body-size limiter for POST /api/images/prepare BEFORE multipart parsing.

    Protects memory and temp-disk spooling against both oversized Content-Length headers and
    unbounded chunked transfer streams while allowing bounded multipart framing overhead.
    """

    def __init__(self, app: Any, *, protected_path: str = "/api/images/prepare") -> None:
        self.app = app
        self.protected_path = protected_path

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST" or scope.get("path") != self.protected_path:
            await self.app(scope, receive, send)
            return

        max_body_bytes = MAX_UPLOAD_BYTES + MAX_MULTIPART_OVERHEAD_BYTES

        # Fast-reject declared Content-Length before reading any request body bytes.
        for header_name, header_val in scope.get("headers", ()):
            if header_name.lower() == b"content-length":
                try:
                    declared_len = int(header_val.decode("ascii").strip())
                except Exception:
                    declared_len = -1
                if declared_len > max_body_bytes:
                    await self._send_413(send)
                    return

        received_bytes = 0
        exceeded = False
        sent_413 = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal received_bytes, exceeded
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                received_bytes += len(chunk)
                if received_bytes > max_body_bytes:
                    exceeded = True
                    raise ImageApiError(
                        f"Request body exceeds maximum allowed upload size of {MAX_UPLOAD_BYTES} bytes",
                        code="file_too_large",
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    )
            return message

        response_started = False

        async def tracked_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if exceeded:
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except ImageApiError as exc:
            if not exceeded and exc.status_code != status.HTTP_413_CONTENT_TOO_LARGE:
                raise
            exceeded = True
        finally:
            if exceeded and not response_started and not sent_413:
                sent_413 = True
                await self._send_413(send)

    @staticmethod
    async def _send_413(send: Any) -> None:
        import json as _json

        body = _json.dumps(
            {
                "detail": f"Uploaded request exceeds maximum allowed size of {MAX_UPLOAD_BYTES} bytes",
                "code": "file_too_large",
            }
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status.HTTP_413_CONTENT_TOO_LARGE,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})


def _get_confirm_lock(lock_key: str) -> threading.Lock:
    with _CONFIRM_LOCKS_GUARD:
        lock = _CONFIRM_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _CONFIRM_LOCKS[lock_key] = lock
        return lock


class ImageApiError(RuntimeError):
    """Domain error mapped cleanly to sanitized HTTP ErrorResponse."""

    def __init__(self, detail: str, *, code: str, status_code: int) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Scope-isolated path helpers (strict containment inside deployment scope)
# ---------------------------------------------------------------------------


def get_scoped_cold_dir(config: ApiConfig) -> Path:
    """Return deployment-isolated cold storage directory."""
    return (
        config.cold_storage_dir
        / str(config.expected_chain_id)
        / config.deployment_id
        / config.expected_image_registry
    ).resolve()


def get_scoped_keys_dir(config: ApiConfig) -> Path:
    """Return deployment-isolated final AES key directory."""
    return (
        config.file_keys_dir
        / str(config.expected_chain_id)
        / config.deployment_id
        / config.expected_image_registry
    ).resolve()


def get_staging_keys_dir(config: ApiConfig) -> Path:
    """Return deployment-isolated staging AES key directory."""
    return (get_scoped_keys_dir(config) / "staging").resolve()


def _safe_staging_key_path(config: ApiConfig, upload_id: str) -> Path:
    if not _SAFE_UPLOAD_ID_RE.fullmatch(upload_id):
        raise ImageApiError("Invalid upload_id format", code="invalid_upload_id", status_code=400)
    staging_dir = get_staging_keys_dir(config)
    candidate = (staging_dir / f"{upload_id}.key").resolve()
    if not candidate.is_relative_to(staging_dir) or candidate.parent != staging_dir:
        raise ImageApiError("Invalid upload_id storage path", code="invalid_upload_id", status_code=400)
    return candidate


def _safe_final_key_path(config: ApiConfig, image_id: int) -> Path:
    if image_id <= 0:
        raise ImageApiError("Invalid image_id", code="invalid_image_id", status_code=400)
    keys_dir = get_scoped_keys_dir(config)
    candidate = (keys_dir / f"image_{image_id}.key").resolve()
    if not candidate.is_relative_to(keys_dir) or candidate.parent != keys_dir:
        raise ImageApiError("Invalid final key storage path", code="invalid_image_id", status_code=400)
    return candidate


def _cold_copy_exists_in_scope(config: ApiConfig, cid: str) -> bool:
    if not cid or not _SAFE_CID_RE.fullmatch(cid) or cid in {".", ".."}:
        return False
    cold_dir = get_scoped_cold_dir(config)
    candidate = (cold_dir / f"{cid}.enc").resolve()
    return candidate.is_relative_to(cold_dir) and candidate.parent == cold_dir and candidate.is_file()


def _to_storage_db_path(path: Path, repo_root: Path) -> str:
    resolved = path.resolve()
    root_resolved = repo_root.resolve()
    if resolved.is_relative_to(root_resolved):
        return resolved.relative_to(root_resolved).as_posix()
    return resolved.as_posix()


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    """Atomically write bytes with fsync to prevent truncated keys on crash."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".{target_path.name}.{secrets.token_hex(8)}.tmp"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _promote_staging_key_crash_safe(staging_path: Path, final_path: Path) -> bytes:
    """Copy staging key atomically to final_path while KEEPING staging_path until Phase 2 commits.

    This guarantees zero AES key loss across every crash boundary:
    - Crash before final_path write -> staging_path still intact.
    - Crash after final_path write, before Phase 2 DB commit -> both intact and byte-identical.
    - Crash after Phase 2 DB commit, before staging unlink -> final_path intact and verified.
    """
    final_bytes: bytes | None = None
    if final_path.is_file():
        data = final_path.read_bytes()
        if len(data) != KEY_SIZE:
            raise ImageApiError("Corrupted finalized encryption key on storage", code="key_corrupted", status_code=500)
        final_bytes = data

    staging_bytes: bytes | None = None
    if staging_path.is_file():
        data = staging_path.read_bytes()
        if len(data) != KEY_SIZE:
            raise ImageApiError("Corrupted staging encryption key on storage", code="key_corrupted", status_code=500)
        staging_bytes = data

    if final_bytes is not None and staging_bytes is not None:
        if not hmac.compare_digest(final_bytes, staging_bytes):
            raise ImageApiError(
                "Conflicting encryption key already exists for this image_id",
                code="key_conflict",
                status_code=409,
            )
        return final_bytes

    if final_bytes is not None:
        return final_bytes

    if staging_bytes is None:
        raise ImageApiError(
            "Staging encryption key is unavailable for this upload",
            code="staging_key_missing",
            status_code=409,
        )

    _atomic_write_bytes(final_path, staging_bytes)
    return staging_bytes


def _cleanup_staging_key_after_commit(staging_path: Path, final_path: Path) -> None:
    """Remove staging key ONLY after verifying final_path exists with identical 32 bytes."""
    if not staging_path.is_file() or not final_path.is_file():
        return
    try:
        final_bytes = final_path.read_bytes()
        staging_bytes = staging_path.read_bytes()
        if len(final_bytes) == KEY_SIZE and hmac.compare_digest(final_bytes, staging_bytes):
            staging_path.unlink(missing_ok=True)
    except OSError:
        LOGGER.warning("Deferred cleanup of redundant staging key after confirmed commit")


# ---------------------------------------------------------------------------
# Upload validation helpers (bounded read + Pillow verification)
# ---------------------------------------------------------------------------


def _read_upload_bounded(upload_file: UploadFile, *, max_bytes: int | None = None) -> bytes:
    """Stream upload in fixed chunks without allocating unbounded memory."""
    limit_bytes = MAX_UPLOAD_BYTES if max_bytes is None else max_bytes
    buf = bytearray()
    stream = upload_file.file
    stream.seek(0)
    while True:
        chunk = stream.read(UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit_bytes:
            raise ImageApiError(
                f"Uploaded file exceeds maximum allowed size of {limit_bytes} bytes",
                code="file_too_large",
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            )
    if not buf:
        raise ImageApiError("Uploaded file is empty", code="empty_file", status_code=400)
    return bytes(buf)


def validate_image_payload(
    raw_bytes: bytes,
    *,
    declared_content_type: str | None = None,
    max_bytes: int | None = None,
    max_pixels: int | None = None,
) -> tuple[str, int, int]:
    """Validate real JPEG/PNG/WebP image via Pillow, enforcing size, pixel limit, and MIME consistency.

    Never trusts filename extensions or client-supplied MIME types.
    Returns (canonical_mime_type, width, height).
    """
    limit_bytes = MAX_UPLOAD_BYTES if max_bytes is None else max_bytes
    limit_pixels = MAX_IMAGE_PIXELS if max_pixels is None else max_pixels
    if not raw_bytes:
        raise ImageApiError("Uploaded file is empty", code="empty_file", status_code=400)
    if len(raw_bytes) > limit_bytes:
        raise ImageApiError(
            f"Uploaded file exceeds maximum allowed size of {limit_bytes} bytes",
            code="file_too_large",
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        )

    old_max_pixels = Image.MAX_IMAGE_PIXELS
    try:
        Image.MAX_IMAGE_PIXELS = limit_pixels
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            try:
                with Image.open(io.BytesIO(raw_bytes)) as img:
                    fmt = (img.format or "").upper()
                    if fmt not in ALLOWED_PILLOW_FORMATS:
                        raise ImageApiError(
                            "Unsupported image format; only JPEG, PNG, and WebP are allowed",
                            code="unsupported_image_format",
                            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                        )
                    width, height = img.size
                    if width <= 0 or height <= 0 or (width * height) > limit_pixels:
                        raise ImageApiError(
                            f"Image dimensions exceed maximum allowed limit of {limit_pixels:,} pixels",
                            code="image_too_many_pixels",
                            status_code=400,
                        )
                    img.verify()
            except ImageApiError:
                raise
            except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
                raise ImageApiError(
                    f"Image rejected by decompression-bomb protection (max {limit_pixels:,} pixels)",
                    code="image_too_many_pixels",
                    status_code=400,
                ) from exc
            except UnidentifiedImageError as exc:
                raise ImageApiError(
                    "Unsupported or unrecognized image format; only JPEG, PNG, and WebP are allowed",
                    code="unsupported_image_format",
                    status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                ) from exc
            except Exception as exc:
                raise ImageApiError(
                    "Image file is corrupted or truncated",
                    code="corrupted_image",
                    status_code=400,
                ) from exc

            # Second pass: decode pixel buffer fully to detect truncated/malformed streams.
            try:
                with Image.open(io.BytesIO(raw_bytes)) as img2:
                    w2, h2 = img2.size
                    if w2 <= 0 or h2 <= 0 or (w2 * h2) > limit_pixels:
                        raise ImageApiError(
                            f"Image dimensions exceed maximum allowed limit of {limit_pixels:,} pixels",
                            code="image_too_many_pixels",
                            status_code=400,
                        )
                    img2.load()
            except ImageApiError:
                raise
            except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
                raise ImageApiError(
                    f"Image rejected by decompression-bomb protection (max {limit_pixels:,} pixels)",
                    code="image_too_many_pixels",
                    status_code=400,
                ) from exc
            except Exception as exc:
                raise ImageApiError(
                    "Image file is corrupted or cannot be decoded",
                    code="corrupted_image",
                    status_code=400,
                ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = old_max_pixels

    detected_mime = ALLOWED_PILLOW_FORMATS[fmt]
    declared = (declared_content_type or "").split(";", 1)[0].strip().lower()
    if declared and declared != "application/octet-stream" and declared != detected_mime:
        raise ImageApiError(
            "Declared Content-Type does not match actual verified image format",
            code="mime_type_mismatch",
            status_code=400,
        )

    return detected_mime, int(width), int(height)


def _sanitize_title(raw_title: str | None, filename: str | None) -> str:
    candidate = (raw_title or "").strip()
    if not candidate and filename:
        candidate = Path(filename).stem.strip()
    if not candidate:
        candidate = "Untitled Image"
    if len(candidate) > 200:
        raise ImageApiError("Image title must not exceed 200 characters", code="invalid_title", status_code=400)
    return candidate


# ---------------------------------------------------------------------------
# Catalog & On-chain metadata enrichment (fail-closed, never trusts DB for on-chain truth)
# ---------------------------------------------------------------------------


def _status_int_to_label(raw_status: int) -> str:
    if raw_status == IMAGE_STATUS_ACTIVE:
        return "Active"
    if raw_status == IMAGE_STATUS_SUSPENDED:
        return "Suspended"
    raise ImageApiError("Image is unregistered on-chain", code="image_not_found", status_code=404)


def build_image_metadata_response(
    *,
    image_row: dict[str, Any],
    state: Any,
    viewer_wallet: str | None,
) -> ImageMetadataResponse:
    """Combine DB catalog fields with live authoritative on-chain, IPFS, cold, and RAM cache state."""
    ctx: DeploymentContext | None = state.deployment_ctx
    if ctx is None:
        raise ImageApiError(
            "Blockchain RPC is unavailable; on-chain image state cannot be verified",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    config: ApiConfig = state.config
    image_id = int(image_row["image_id"])

    try:
        onchain = get_image_record(ctx, image_id)
        price_wei, sale_enabled = get_sale_terms(ctx, image_id)
        has_access_val: bool | None = (
            bool(check_access(ctx, image_id, viewer_wallet)) if viewer_wallet is not None else None
        )
    except BlockchainError as exc:
        LOGGER.warning("On-chain metadata query failed for image_id=%s: %s", image_id, type(exc).__name__)
        raise ImageApiError(
            "Blockchain RPC error while reading authoritative image state",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    status_label = _status_int_to_label(int(onchain["status"]))
    onchain_cid = str(onchain["cid"])
    onchain_hash_hex = "0x" + bytes(onchain["original_hash"]).hex()
    reg_ts = int(onchain.get("registered_at", 0))
    registered_dt = (
        datetime.fromtimestamp(reg_ts, tz=timezone.utc)
        if reg_ts > 0
        else image_row["registered_at"]
    )

    cache_key = CacheKey(
        chain_id=config.expected_chain_id,
        deployment_id=config.deployment_id,
        registry_address=config.expected_image_registry,
        image_id=image_id,
    )
    in_ram_cache = state.ram_cache.contains(cache_key)

    in_ipfs: bool | None
    try:
        in_ipfs = bool(state.ipfs_is_pinned_fn(onchain_cid, api_url=config.ipfs_api_url, timeout=2.0))
    except Exception:
        in_ipfs = None

    in_cold_storage = _cold_copy_exists_in_scope(config, onchain_cid)

    return ImageMetadataResponse(
        image_id=image_id,
        title=str(image_row["title"]),
        owner=Web3.to_checksum_address(str(onchain["owner"])),
        cid=onchain_cid,
        original_hash=onchain_hash_hex,
        size_bytes=int(image_row["size_bytes"]),
        encrypted_size_bytes=int(image_row["encrypted_size_bytes"]),
        mime_type=image_row["mime_type"],
        status=status_label,  # type: ignore[arg-type]
        registered_at=registered_dt,
        sale=SaleTermsResponse(price_wei=str(int(price_wei)), enabled=bool(sale_enabled)),
        has_access=has_access_val,
        in_ram_cache=in_ram_cache,
        in_ipfs=in_ipfs,
        in_cold_storage=in_cold_storage,
    )


# ---------------------------------------------------------------------------
# Non-custodial upload prepare, confirm, and safe expired-upload recovery
# ---------------------------------------------------------------------------


def prepare_upload_service(
    *,
    raw_bytes: bytes,
    declared_content_type: str | None,
    filename: str | None,
    title: str | None,
    owner_wallet: str,
    state: Any,
    max_pixels: int | None = None,
    ttl_seconds: int = PENDING_UPLOAD_TTL_SECONDS,
    now: datetime | None = None,
) -> PrepareUploadResponse:
    """Validate image, encrypt AES-256-GCM, pin IPFS + cold backup, persist staging key & pending_uploads."""
    config: ApiConfig = state.config
    owner_lower = normalize_eth_address(owner_wallet, "owner_wallet")
    cleaned_title = _sanitize_title(title, filename)

    mime_type, width, height = validate_image_payload(
        raw_bytes,
        declared_content_type=declared_content_type,
        max_bytes=None,
        max_pixels=max_pixels,
    )

    original_hash_bytes = sha256_bytes(raw_bytes)
    original_hash_hex = original_hash_bytes.hex()
    encrypted_bytes, aes_key = encrypt_image(raw_bytes)

    try:
        cid = str(
            state.ipfs_add_fn(
                encrypted_bytes,
                api_url=config.ipfs_api_url,
                filename="image.enc",
            )
        )
    except (IpfsError, Exception) as exc:
        LOGGER.warning("IPFS pin failed during prepare: %s", type(exc).__name__)
        raise ImageApiError(
            "Unable to store encrypted image in IPFS",
            code="ipfs_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    cold_dir = get_scoped_cold_dir(config)
    cold_path = save_cold_copy(cold_dir, cid, encrypted_bytes)

    upload_id = secrets.token_hex(16)
    staging_key_path = _safe_staging_key_path(config, upload_id)
    _atomic_write_bytes(staging_key_path, aes_key)

    created_dt = (now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)).replace(
        microsecond=0
    )
    expires_dt = created_dt + timedelta(seconds=ttl_seconds)

    try:
        with get_connection(config.database_url) as conn:
            create_pending_upload(
                conn,
                upload_id=upload_id,
                chain_id=config.expected_chain_id,
                deployment_id=config.deployment_id,
                registry_address=config.expected_image_registry,
                owner_address=owner_lower,
                title=cleaned_title,
                mime_type=mime_type,
                size_bytes=len(raw_bytes),
                encrypted_size_bytes=len(encrypted_bytes),
                cid=cid,
                original_hash=original_hash_hex,
                cold_path=_to_storage_db_path(cold_path, config.repo_root),
                staging_key_path=_to_storage_db_path(staging_key_path, config.repo_root),
                expires_at=expires_dt,
                created_at=created_dt,
            )
    except Exception as exc:
        staging_key_path.unlink(missing_ok=True)
        LOGGER.warning("Database insert failed during prepare: %s", type(exc).__name__)
        raise ImageApiError(
            "Unable to persist pending upload record",
            code="database_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    return PrepareUploadResponse(
        upload_id=upload_id,
        title=cleaned_title,
        mime_type=mime_type,  # type: ignore[arg-type]
        size_bytes=len(raw_bytes),
        encrypted_size_bytes=len(encrypted_bytes),
        width=width,
        height=height,
        cid=cid,
        original_hash="0x" + original_hash_hex,
        chain_id=config.expected_chain_id,
        deployment_id=config.deployment_id,
        registry_address=Web3.to_checksum_address(config.expected_image_registry),
        status="pending",
        expires_at=expires_dt,
    )


def _verify_registration_tx_on_chain(
    *,
    ctx: DeploymentContext,
    config: ApiConfig,
    tx_hash: str,
    expected_owner: str,
    expected_cid: str,
    expected_hash_hex: str,
) -> tuple[int, dict[str, Any]]:
    """Independently verify receipt, tx.from, tx.to, ImageRegistered event, and getImage(imageId)."""
    try:
        actual_chain_id = int(ctx.w3.eth.chain_id)
    except Exception as exc:
        raise ImageApiError(
            "Blockchain RPC unavailable during upload confirmation",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    if actual_chain_id != int(config.expected_chain_id):
        raise ImageApiError(
            "Connected blockchain chainId does not match active deployment scope",
            code="chain_id_mismatch",
            status_code=409,
        )

    try:
        receipt = ctx.w3.eth.get_transaction_receipt(tx_hash)
    except TransactionNotFound as exc:
        raise ImageApiError(
            "Transaction receipt not found on chain",
            code="tx_not_found",
            status_code=409,
        ) from exc
    except Exception as exc:
        raise ImageApiError(
            "Blockchain RPC error while reading transaction receipt",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    if receipt is None:
        raise ImageApiError("Transaction receipt not found on chain", code="tx_not_found", status_code=409)

    if int(receipt.get("status", 0)) != 1:
        raise ImageApiError(
            "Registration transaction reverted on-chain (status != 1)",
            code="tx_reverted",
            status_code=400,
        )

    try:
        tx = ctx.w3.eth.get_transaction(tx_hash)
    except Exception as exc:
        raise ImageApiError(
            "Blockchain RPC error while reading transaction details",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    tx_from_raw = tx.get("from") or receipt.get("from")
    tx_to_raw = tx.get("to") if tx.get("to") is not None else receipt.get("to")
    if not tx_from_raw:
        raise ImageApiError("Transaction sender missing", code="tx_sender_mismatch", status_code=400)
    tx_from = normalize_eth_address(str(tx_from_raw), "tx.from")
    if tx_from != expected_owner:
        raise ImageApiError(
            "Transaction sender (tx.from) does not match authenticated upload owner",
            code="tx_sender_mismatch",
            status_code=403,
        )

    if not tx_to_raw:
        raise ImageApiError(
            "Transaction target (tx.to) does not match active ImageRegistry contract",
            code="tx_target_mismatch",
            status_code=400,
        )
    tx_to = normalize_eth_address(str(tx_to_raw), "tx.to")
    if tx_to != config.expected_image_registry:
        raise ImageApiError(
            "Transaction target (tx.to) does not match active ImageRegistry contract",
            code="tx_target_mismatch",
            status_code=400,
        )

    # Strictly filter logs to the exact configured ImageRegistry contract address before decoding!
    registry_logs = [
        log
        for log in receipt.get("logs", [])
        if str(log.get("address", "")).lower() == config.expected_image_registry
    ]
    matched_image_ids: list[int] = []
    saw_any_registered_event = False
    event_abi = ctx.image_registry.events.ImageRegistered()
    for log in registry_logs:
        try:
            decoded = event_abi.process_log(log)
        except Exception:
            continue
        if str(decoded.get("address", "")).lower() != config.expected_image_registry:
            continue
        saw_any_registered_event = True
        args = decoded["args"]
        ev_owner = normalize_eth_address(str(args["owner"]), "event.owner")
        ev_cid = str(args["cid"])
        ev_hash_hex = bytes(args["originalHash"]).hex()
        if ev_owner == expected_owner and ev_cid == expected_cid and ev_hash_hex == expected_hash_hex:
            matched_image_ids.append(int(args["imageId"]))

    if not matched_image_ids:
        if saw_any_registered_event:
            raise ImageApiError(
                "ImageRegistered event metadata (owner, CID, or SHA-256) does not match pending upload",
                code="event_metadata_mismatch",
                status_code=400,
            )
        raise ImageApiError(
            "No valid ImageRegistered event from active ImageRegistry found in transaction receipt",
            code="event_missing",
            status_code=400,
        )

    image_id = matched_image_ids[0]
    try:
        record = get_image_record(ctx, image_id)
    except BlockchainError as exc:
        raise ImageApiError(
            "Failed to verify registered image via ImageRegistry.getImage",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    if (
        str(record["owner"]).lower() != expected_owner
        or str(record["cid"]) != expected_cid
        or bytes(record["original_hash"]).hex() != expected_hash_hex
    ):
        raise ImageApiError(
            "On-chain ImageRegistry.getImage record does not match pending upload",
            code="onchain_record_mismatch",
            status_code=400,
        )
    if int(record["status"]) != IMAGE_STATUS_ACTIVE:
        raise ImageApiError(
            "On-chain image is not in Active status",
            code="image_not_active",
            status_code=409,
        )

    return image_id, record


def _verify_key_matches_cold_copy(
    *,
    config: ApiConfig,
    cid: str,
    expected_hash_hex: str,
    key_bytes: bytes,
) -> None:
    """Confirm the 32-byte AES key decrypts the scoped cold copy to expected original_hash."""
    cold_dir = get_scoped_cold_dir(config)
    try:
        encrypted = load_cold_copy(cold_dir, cid)
        plaintext = decrypt_image(encrypted, key_bytes)
        if not verify_sha256(plaintext, bytes.fromhex(expected_hash_hex)):
            raise ValueError("SHA-256 mismatch")
    except Exception as exc:
        raise ImageApiError(
            "Stored encryption key failed integrity verification against encrypted backup",
            code="key_integrity_mismatch",
            status_code=409,
        ) from exc


def confirm_upload_service(
    *,
    upload_id: str,
    tx_hash: str,
    title: str | None,
    owner_wallet: str,
    state: Any,
    before_phase2_hook: Callable[[int, Path], None] | None = None,
) -> ConfirmUploadResponse:
    """Independently verify on-chain registration and execute crash-safe two-phase finalization."""
    config: ApiConfig = state.config
    ctx: DeploymentContext | None = state.deployment_ctx
    if ctx is None:
        raise ImageApiError(
            "Blockchain RPC is unavailable; cannot confirm upload",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    owner_lower = normalize_eth_address(owner_wallet, "owner_wallet")
    try:
        tx_hash_norm = normalize_tx_hash(tx_hash, "tx_hash")
    except QueryValidationError as exc:
        raise ImageApiError("Invalid Ethereum transaction hash", code="invalid_tx_hash", status_code=400) from exc

    staging_path = _safe_staging_key_path(config, upload_id)
    cleaned_title = title.strip() if title is not None else None
    if cleaned_title is not None and not (1 <= len(cleaned_title) <= 200):
        raise ImageApiError("Title must be between 1 and 200 characters", code="invalid_title", status_code=400)

    with get_connection(config.database_url) as conn:
        upload = get_pending_upload(
            conn,
            upload_id=upload_id,
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
            registry_address=config.expected_image_registry,
        )

    if upload is None:
        raise ImageApiError("Pending upload not found in active deployment scope", code="upload_not_found", status_code=404)
    if upload["owner_address"] != owner_lower:
        raise ImageApiError(
            "You are not authorized to confirm another user's pending upload",
            code="upload_owner_mismatch",
            status_code=403,
        )

    # Fast-path idempotency for already-confirmed upload with identical tx_hash.
    if upload["status"] == "confirmed":
        if upload["confirmed_tx_hash"] != tx_hash_norm:
            raise ImageApiError(
                "Upload is already confirmed with a different transaction hash",
                code="tx_hash_conflict",
                status_code=409,
            )
        confirmed_image_id = int(upload["confirmed_image_id"])
        final_path = _safe_final_key_path(config, confirmed_image_id)
        _promote_staging_key_crash_safe(staging_path, final_path)
        _cleanup_staging_key_after_commit(staging_path, final_path)
        with get_connection(config.database_url) as conn:
            image_row = get_image(
                conn,
                chain_id=config.expected_chain_id,
                deployment_id=config.deployment_id,
                registry_address=config.expected_image_registry,
                image_id=confirmed_image_id,
            )
        if image_row is None:
            raise ImageApiError("Confirmed image metadata missing from catalog", code="catalog_inconsistent", status_code=500)
        metadata = build_image_metadata_response(image_row=image_row, state=state, viewer_wallet=owner_lower)
        return ConfirmUploadResponse(
            upload_id=upload_id,
            status="confirmed",
            idempotent=True,
            tx_hash=tx_hash_norm,
            image=metadata,
        )

    if upload["status"] not in {"pending", "confirming"}:
        raise ImageApiError(
            f"Upload cannot be confirmed from status '{upload['status']}'",
            code="upload_terminal_status",
            status_code=409,
        )

    # Independent on-chain verification (never trusts client image_id; works even after TTL if key intact!).
    image_id, onchain_record = _verify_registration_tx_on_chain(
        ctx=ctx,
        config=config,
        tx_hash=tx_hash_norm,
        expected_owner=owner_lower,
        expected_cid=str(upload["cid"]),
        expected_hash_hex=str(upload["original_hash"]),
    )

    final_path = _safe_final_key_path(config, image_id)
    # Verify key exists (staging or already promoted during recovery) & matches cold backup BEFORE Phase 1!
    candidate_key_path = final_path if final_path.is_file() else staging_path
    if not candidate_key_path.is_file():
        raise ImageApiError(
            "Staging encryption key is missing and cannot be recovered",
            code="staging_key_missing",
            status_code=409,
        )
    candidate_key = candidate_key_path.read_bytes()
    if len(candidate_key) != KEY_SIZE:
        raise ImageApiError("Corrupted encryption key file", code="key_corrupted", status_code=500)
    _verify_key_matches_cold_copy(
        config=config,
        cid=str(upload["cid"]),
        expected_hash_hex=str(upload["original_hash"]),
        key_bytes=candidate_key,
    )

    # Serialize concurrent confirmations of the same upload_id inside this single-worker process
    # so atomic filesystem key promotion + Phase 1/2 transitions never race on Windows os.replace.
    confirm_lock = _get_confirm_lock(
        f"{config.expected_chain_id}:{config.deployment_id}:{config.expected_image_registry}:{upload_id}"
    )
    with confirm_lock:
        # Phase 1: atomic pending -> confirming claim (prevents foreign tx_hash / image_id reuse via UNIQUE constraints).
        try:
            with get_connection(config.database_url) as conn:
                phase1 = begin_confirm_pending_upload(
                    conn,
                    upload_id=upload_id,
                    chain_id=config.expected_chain_id,
                    deployment_id=config.deployment_id,
                    registry_address=config.expected_image_registry,
                    owner_address=owner_lower,
                    confirmed_image_id=image_id,
                    confirmed_tx_hash=tx_hash_norm,
                    title=cleaned_title,
                )
        except psycopg.errors.UniqueViolation as exc:
            raise ImageApiError(
                "Transaction hash or image_id is already bound to another upload",
                code="tx_already_confirmed",
                status_code=409,
            ) from exc
        except StateTransitionError as exc:
            raise ImageApiError(str(exc), code="upload_state_conflict", status_code=409) from exc
        except LookupError as exc:
            raise ImageApiError("Pending upload not found", code="upload_not_found", status_code=404) from exc

        was_already_confirmed = phase1["state"] == "already_confirmed"

        # Crash-safe key promotion: atomically copy to final_path while KEEPING staging_path until Phase 2 commits!
        _promote_staging_key_crash_safe(staging_path, final_path)

        if before_phase2_hook is not None:
            before_phase2_hook(image_id, final_path)

        # Phase 2: atomic images upsert + pending_uploads -> confirmed.
        reg_ts = int(onchain_record.get("registered_at", 0))
        confirmed_at = (
            datetime.fromtimestamp(reg_ts, tz=timezone.utc)
            if reg_ts > 0
            else datetime.now(timezone.utc)
        )
        try:
            with get_connection(config.database_url) as conn:
                phase2 = finalize_pending_upload_and_upsert_image(
                    conn,
                    upload_id=upload_id,
                    chain_id=config.expected_chain_id,
                    deployment_id=config.deployment_id,
                    registry_address=config.expected_image_registry,
                    owner_address=owner_lower,
                    confirmed_image_id=image_id,
                    confirmed_tx_hash=tx_hash_norm,
                    confirmed_at=confirmed_at,
                )
        except StateTransitionError as exc:
            raise ImageApiError(str(exc), code="upload_state_conflict", status_code=409) from exc

        # Post-commit cleanup: safe unlink of staging_path ONLY after verifying final_path is durable and identical.
        _cleanup_staging_key_after_commit(staging_path, final_path)

    metadata = build_image_metadata_response(
        image_row=phase2["image"],
        state=state,
        viewer_wallet=owner_lower,
    )
    return ConfirmUploadResponse(
        upload_id=upload_id,
        status="confirmed",
        idempotent=was_already_confirmed,
        tx_hash=tx_hash_norm,
        image=metadata,
    )


def reconcile_expired_pending_uploads(
    *,
    state: Any,
    now: datetime | None = None,
) -> dict[str, int]:
    """On-demand safe reconciliation for expired/confirming uploads (NO background daemon).

    Hardened LAB3-09B-GATE safety invariants:
    - Serializes per-upload via _get_confirm_lock so it NEVER races with confirm_upload_service.
    - If RPC is unavailable, preserves ALL staging keys untouched and returns immediately.
    - Checks ImageRegistered(owner, originalHash) on-chain:
      - If found -> automatically recovers (promotes key + finalizes 'confirmed').
      - If NOT found in the current block -> CONSERVATIVELY PRESERVES the staging key and
        keeps the row confirmable ('pending'), because absence in the current block cannot
        prove a user-signed registerImage tx will not confirm in a later block.
    - NEVER deletes staging keys, IPFS objects, cold copies, or keys of other deployments.
    """
    config: ApiConfig = state.config
    ctx: DeploymentContext | None = state.deployment_ctx
    stats = {"recovered": 0, "preserved_unconfirmed": 0, "skipped_rpc_unavailable": 0}

    with get_connection(config.database_url) as conn:
        candidates = list_recoverable_pending_uploads(
            conn,
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
            registry_address=config.expected_image_registry,
            now=now,
        )

    if not candidates:
        return stats
    if ctx is None:
        stats["skipped_rpc_unavailable"] = len(candidates)
        return stats

    for row in candidates:
        upload_id = str(row["upload_id"])
        lock_key = f"{config.expected_chain_id}:{config.deployment_id}:{config.expected_image_registry}:{upload_id}"
        owner_checksum = Web3.to_checksum_address(str(row["owner_address"]))
        orig_hash_bytes = bytes.fromhex(str(row["original_hash"]))

        # Re-read status under confirm lock? No: confirm_upload_service acquires confirm_lock itself,
        # so we inspect on-chain logs first and only call confirm_upload_service (which locks) when found,
        # or hold confirm_lock briefly to verify status hasn't changed while preserving staging key!
        try:
            logs = ctx.image_registry.events.ImageRegistered.get_logs(
                from_block=0,
                to_block="latest",
                argument_filters={"owner": owner_checksum, "originalHash": orig_hash_bytes},
            )
        except Exception:
            stats["skipped_rpc_unavailable"] += 1
            continue

        matched_log = next(
            (ev for ev in logs if str(ev["args"]["cid"]) == str(row["cid"])),
            None,
        )
        if matched_log is not None:
            raw_tx_hash = matched_log["transactionHash"]
            tx_hex = raw_tx_hash.hex() if hasattr(raw_tx_hash, "hex") else str(raw_tx_hash)
            tx_hex = "0x" + tx_hex.removeprefix("0x")
            try:
                confirm_upload_service(
                    upload_id=upload_id,
                    tx_hash=tx_hex,
                    title=None,
                    owner_wallet=str(row["owner_address"]),
                    state=state,
                )
                stats["recovered"] += 1
            except ImageApiError:
                stats["skipped_rpc_unavailable"] += 1
            continue

        # Conservative key preservation: absence in current block does NOT rule out a pending/late
        # user-signed registerImage tx; preserve staging key & keep row confirmable!
        with _get_confirm_lock(lock_key):
            with get_connection(config.database_url) as conn:
                fresh = get_pending_upload(
                    conn,
                    upload_id=upload_id,
                    chain_id=config.expected_chain_id,
                    deployment_id=config.deployment_id,
                    registry_address=config.expected_image_registry,
                )
            if fresh is not None and fresh["status"] == "pending":
                stats["preserved_unconfirmed"] += 1

    return stats


# ---------------------------------------------------------------------------
# Fail-closed download & server-side reference integrity check
# ---------------------------------------------------------------------------


def _retrieve_verified_image_for_user(
    *,
    image_id: int,
    wallet_lower: str,
    state: Any,
    log_user_access: bool,
) -> tuple[dict[str, Any], Any]:
    """Shared fail-closed retrieval helper reusing RAMCache.retrieve_image_with_cache."""
    config: ApiConfig = state.config
    ctx: DeploymentContext | None = state.deployment_ctx

    with get_connection(config.database_url) as conn:
        image_row = get_image(
            conn,
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
            registry_address=config.expected_image_registry,
            image_id=image_id,
        )
    if image_row is None:
        raise ImageApiError("Image not found in active deployment scope", code="image_not_found", status_code=404)

    t0 = time.perf_counter()

    def _safe_log(event_status: str, source: str, bytes_served: int) -> None:
        if not log_user_access:
            return
        elapsed = max(0, int(round((time.perf_counter() - t0) * 1000.0)))
        try:
            with get_connection(config.database_url) as log_conn:
                record_access_log(
                    log_conn,
                    chain_id=config.expected_chain_id,
                    deployment_id=config.deployment_id,
                    registry_address=config.expected_image_registry,
                    image_id=image_id,
                    requester_address=wallet_lower,
                    request_type="user",
                    status=event_status,
                    source=source,
                    duration_ms=elapsed,
                    bytes_served=bytes_served,
                )
        except Exception as log_exc:
            LOGGER.warning("Failed to record access_log event: %s", type(log_exc).__name__)

    if ctx is None:
        _safe_log("error", "none", 0)
        raise ImageApiError(
            "Blockchain RPC is unavailable; access cannot be verified (fail-closed)",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    rpc_failed = [False]

    def _has_access_probe(img_id: int, user_addr: str) -> bool:
        try:
            return bool(check_access(ctx, img_id, user_addr))
        except Exception:
            rpc_failed[0] = True
            raise

    def _get_record_probe(img_id: int) -> dict[str, Any]:
        try:
            return get_image_record(ctx, img_id)
        except Exception:
            rpc_failed[0] = True
            raise

    cache_key = CacheKey(
        chain_id=config.expected_chain_id,
        deployment_id=config.deployment_id,
        registry_address=config.expected_image_registry,
        image_id=image_id,
    )

    try:
        result = retrieve_image_with_cache(
            cache=state.ram_cache,
            cache_key=cache_key,
            user_address=wallet_lower,
            cold_dir=get_scoped_cold_dir(config),
            keys_dir=get_scoped_keys_dir(config),
            has_access_fn=_has_access_probe,
            get_record_fn=_get_record_probe,
            ipfs_cat_fn=lambda cid: state.ipfs_cat_fn(cid, api_url=config.ipfs_api_url),
            expected_encrypted_size=int(image_row["encrypted_size_bytes"]),
            load_key_fn=load_key,
        )
    except AccessDeniedError as exc:
        if rpc_failed[0]:
            _safe_log("error", "none", 0)
            raise ImageApiError(
                "Blockchain RPC failed during access check (fail-closed)",
                code="blockchain_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc
        _safe_log("denied", "none", 0)
        raise ImageApiError(
            "Access denied: wallet does not hold active on-chain permission for this image",
            code="access_denied",
            status_code=status.HTTP_403_FORBIDDEN,
        ) from exc
    except (IntegrityMismatchError, SizeMismatchError) as exc:
        _safe_log("error", "none", 0)
        raise ImageApiError(
            "Image integrity verification failed (AES-GCM or SHA-256 mismatch)",
            code="integrity_mismatch",
            status_code=status.HTTP_409_CONFLICT,
        ) from exc
    except (StorageVerificationError, FileNotFoundError) as exc:
        _safe_log("error", "none", 0)
        raise ImageApiError(
            "Encrypted image or decryption key is unavailable in storage",
            code="storage_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc
    except BlockchainError as exc:
        _safe_log("error", "none", 0)
        raise ImageApiError(
            "Blockchain RPC error while reading on-chain image record",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    _safe_log("success", result.source, len(result.plaintext))
    return image_row, result


# ---------------------------------------------------------------------------
# FastAPI Router factory (keeps dependencies cleanly wired without circular imports)
# ---------------------------------------------------------------------------


def build_images_router(
    *,
    get_app_state_dep: Callable[..., Any],
    get_current_principal_dep: Callable[..., AuthenticatedPrincipal],
    get_optional_principal_dep: Callable[..., AuthenticatedPrincipal | None],
) -> APIRouter:
    """Create the LAB3-09B FastAPI router for Images, Upload, Download, and Integrity."""
    router = APIRouter(prefix="/api/images", tags=["Images"])

    @router.get(
        "",
        summary="List image metadata catalog in the active deployment scope",
        response_model=ImageListResponse,
        response_model_exclude_unset=True,
        openapi_extra={"security": [{}]},
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Invalid owner address filter."},
            401: {"model": ErrorResponse, "description": "Invalid Bearer token or missing session for owner statistics."},
            503: {"model": ErrorResponse, "description": "Database or Blockchain RPC unavailable."},
        },
    )
    def api_list_images(
        owner: str | None = Query(default=None, description="Optional 0x Ethereum owner address filter."),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=JS_SAFE_INTEGER),
        include_owner_stats: bool = Query(default=False, description="Include the authenticated wallet's successful delivery count."),
        principal: AuthenticatedPrincipal | None = Depends(get_optional_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> ImageListResponse:
        config: ApiConfig = state.config
        viewer = principal.session.wallet_address if principal is not None else None
        if include_owner_stats and viewer is None:
            raise ImageApiError("Sign in to read your delivery totals", code="auth_required", status_code=401)
        owner_filter: str | None = None
        if owner is not None and owner.strip():
            try:
                owner_filter = normalize_eth_address(owner, "owner")
            except QueryValidationError as exc:
                raise ImageApiError("Invalid owner wallet address filter", code="invalid_address", status_code=400) from exc

        owner_stats: dict[str, int | None] = {}
        try:
            with get_connection(config.database_url) as conn:
                rows = list_images(
                    conn,
                    chain_id=config.expected_chain_id,
                    deployment_id=config.deployment_id,
                    registry_address=config.expected_image_registry,
                    owner_address=owner_filter,
                    limit=limit,
                    offset=offset,
                )
                if include_owner_stats:
                    try:
                        # Registration verifies the on-chain owner. ImageRegistry has no ownership transfer.
                        with conn.transaction(), conn.cursor() as cursor:
                            cursor.execute(
                                """
                                SELECT COUNT(*) AS deliveries
                                FROM images AS i
                                JOIN access_log AS a USING (chain_id, deployment_id, registry_address, image_id)
                                WHERE i.chain_id = %s AND i.deployment_id = %s AND i.registry_address = %s
                                  AND i.owner_address = %s AND a.request_type = 'user' AND a.status = 'success'
                                """,
                                (config.expected_chain_id, config.deployment_id, config.expected_image_registry,
                                 normalize_eth_address(viewer, "viewer")),
                            )
                            owner_stats["owner_successful_downloads"] = int(cursor.fetchone()["deliveries"])
                    except psycopg.Error as exc:
                        LOGGER.warning("Owner delivery statistics unavailable: %s", type(exc).__name__)
                        owner_stats["owner_successful_downloads"] = None
        except Exception as exc:
            LOGGER.warning("Database error listing images: %s", type(exc).__name__)
            raise ImageApiError(
                "Image catalog storage temporarily unavailable",
                code="database_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        items = [
            build_image_metadata_response(image_row=row, state=state, viewer_wallet=viewer)
            for row in rows
        ]
        return ImageListResponse(
            items=items,
            total_returned=len(items),
            limit=limit,
            offset=offset,
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
            **owner_stats,
        )

    @router.post(
        "/prepare",
        summary="Validate, encrypt (AES-256-GCM), pin to IPFS + cold storage, and create pending upload",
        response_model=PrepareUploadResponse,
        status_code=status.HTTP_201_CREATED,
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Empty, corrupted, pixel-limit, or MIME-mismatch image."},
            401: {"model": ErrorResponse, "description": "Valid Bearer session token required."},
            413: {"model": ErrorResponse, "description": "File exceeds 10 MiB limit."},
            415: {"model": ErrorResponse, "description": "Unsupported image format (only JPEG/PNG/WebP allowed)."},
            503: {"model": ErrorResponse, "description": "IPFS or PostgreSQL unavailable."},
        },
    )
    def api_prepare_upload(
        file: UploadFile = File(..., description="JPEG, PNG, or WebP image file (max 10 MiB)."),
        title: str | None = Form(default=None, max_length=200, description="Optional image title."),
        principal: AuthenticatedPrincipal = Depends(get_current_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> PrepareUploadResponse:
        try:
            raw_bytes = _read_upload_bounded(file)
        finally:
            try:
                file.file.close()
            except Exception:
                pass
        return prepare_upload_service(
            raw_bytes=raw_bytes,
            declared_content_type=file.content_type,
            filename=file.filename,
            title=title,
            owner_wallet=principal.session.wallet_address,
            state=state,
        )

    @router.post(
        "/confirm",
        summary="Verify on-chain registerImage tx and finalize upload with crash-safe key promotion",
        response_model=ConfirmUploadResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Reverted tx, wrong contract, or metadata mismatch."},
            401: {"model": ErrorResponse, "description": "Valid Bearer session token required."},
            403: {"model": ErrorResponse, "description": "Upload or transaction belongs to another wallet."},
            404: {"model": ErrorResponse, "description": "Pending upload not found in active deployment scope."},
            409: {"model": ErrorResponse, "description": "Tx not found, already bound, or key missing."},
            503: {"model": ErrorResponse, "description": "Blockchain RPC or PostgreSQL unavailable."},
        },
    )
    def api_confirm_upload(
        payload: ConfirmUploadRequest,
        principal: AuthenticatedPrincipal = Depends(get_current_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> ConfirmUploadResponse:
        return confirm_upload_service(
            upload_id=payload.upload_id,
            tx_hash=payload.tx_hash,
            title=payload.title,
            owner_wallet=principal.session.wallet_address,
            state=state,
        )

    @router.get(
        "/{image_id}",
        summary="Get authoritative image metadata and storage/cache status",
        response_model=ImageMetadataResponse,
        openapi_extra={"security": [{}]},
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Invalid uint256 image ID."},
            401: {"model": ErrorResponse, "description": "Invalid Bearer token when Authorization header is provided."},
            404: {"model": ErrorResponse, "description": "Image not found in active deployment scope."},
            503: {"model": ErrorResponse, "description": "Database or Blockchain RPC unavailable."},
        },
    )
    def api_get_image(
        image_id: int,
        principal: AuthenticatedPrincipal | None = Depends(get_optional_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> ImageMetadataResponse:
        if not 0 < image_id <= UINT256_MAX:
            raise ImageApiError("image_id must be a positive uint256", code="invalid_image_id", status_code=400)
        config: ApiConfig = state.config
        try:
            with get_connection(config.database_url) as conn:
                row = get_image(
                    conn,
                    chain_id=config.expected_chain_id,
                    deployment_id=config.deployment_id,
                    registry_address=config.expected_image_registry,
                    image_id=image_id,
                )
        except Exception as exc:
            LOGGER.warning("Database error reading image_id=%s: %s", image_id, type(exc).__name__)
            raise ImageApiError(
                "Image catalog storage temporarily unavailable",
                code="database_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        if row is None:
            raise ImageApiError("Image not found in active deployment scope", code="image_not_found", status_code=404)

        viewer = principal.session.wallet_address if principal is not None else None
        return build_image_metadata_response(image_row=row, state=state, viewer_wallet=viewer)

    @router.get(
        "/{image_id}/content",
        summary="Fail-closed download of decrypted image bytes (RAM -> IPFS -> Cold)",
        response_class=Response,
        responses={
            422: VALIDATION_ERROR_DOC,
            200: {
                "content": {
                    mime: {"schema": {"type": "string", "format": "binary"}}
                    for mime in ALLOWED_PILLOW_FORMATS.values()
                },
                "headers": {
                    "X-Storage-Source": {"schema": {"type": "string", "enum": ["ram_cache", "ipfs", "cold_storage"]}},
                    "X-Original-SHA256": {"schema": {"type": "string"}},
                    "Cache-Control": {"schema": {"type": "string", "const": "no-store"}},
                },
                "description": "Decrypted verified image bytes with X-Storage-Source and X-Original-SHA256 headers.",
            },
            400: {"model": ErrorResponse, "description": "Invalid uint256 image ID."},
            401: {"model": ErrorResponse, "description": "Valid Bearer session token required."},
            403: {"model": ErrorResponse, "description": "Access denied by on-chain AccessPayment.hasAccess."},
            404: {"model": ErrorResponse, "description": "Image not found in active deployment scope."},
            409: {"model": ErrorResponse, "description": "AES-GCM or SHA-256 integrity verification failed."},
            503: {"model": ErrorResponse, "description": "RPC or off-chain storage unavailable (fail-closed)."},
        },
    )
    def api_download_image_content(
        image_id: int,
        principal: AuthenticatedPrincipal = Depends(get_current_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> Response:
        if not 0 < image_id <= UINT256_MAX:
            raise ImageApiError("image_id must be a positive uint256", code="invalid_image_id", status_code=400)
        image_row, result = _retrieve_verified_image_for_user(
            image_id=image_id,
            wallet_lower=principal.session.wallet_address,
            state=state,
            log_user_access=True,
        )
        return Response(
            content=result.plaintext,
            media_type=str(image_row["mime_type"]),
            headers={
                "Cache-Control": "no-store",
                "X-Storage-Source": result.source,
                "X-Original-SHA256": result.expected_hash_hex,
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post(
        "/{image_id}/verify-integrity",
        summary="Server-side reference AES-256-GCM + SHA-256 integrity verification (does not log user download)",
        response_model=VerifyIntegrityResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Invalid uint256 image ID."},
            401: {"model": ErrorResponse, "description": "Valid Bearer session token required."},
            403: {"model": ErrorResponse, "description": "Access denied by on-chain AccessPayment.hasAccess."},
            404: {"model": ErrorResponse, "description": "Image not found in active deployment scope."},
            409: {"model": ErrorResponse, "description": "AES-GCM or SHA-256 integrity verification failed."},
            503: {"model": ErrorResponse, "description": "RPC or off-chain storage unavailable (fail-closed)."},
        },
    )
    def api_verify_image_integrity(
        image_id: int,
        principal: AuthenticatedPrincipal = Depends(get_current_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> VerifyIntegrityResponse:
        if not 0 < image_id <= UINT256_MAX:
            raise ImageApiError("image_id must be a positive uint256", code="invalid_image_id", status_code=400)
        image_row, result = _retrieve_verified_image_for_user(
            image_id=image_id,
            wallet_lower=principal.session.wallet_address,
            state=state,
            log_user_access=False,  # Never pollute user demand telemetry / ML features!
        )
        matches = hmac.compare_digest(result.expected_hash_hex, result.computed_hash_hex)
        return VerifyIntegrityResponse(
            image_id=image_id,
            cid=str(image_row["cid"]),
            source=result.source,  # type: ignore[arg-type]
            expected_hash=result.expected_hash_hex,
            computed_hash=result.computed_hash_hex,
            aes_gcm_valid=True,
            sha256_matches=matches,
            verified=matches,
            checked_at=datetime.now(timezone.utc),
        )

    return router
