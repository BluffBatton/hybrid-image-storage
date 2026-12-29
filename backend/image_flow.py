"""Core off-chain upload, retrieval, and integrity-verification flows (Lab 2)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from backend.crypto_storage import (
    decrypt_image,
    encrypt_image,
    load_cold_copy,
    load_key,
    save_cold_copy,
    save_key,
    sha256_bytes,
    verify_sha256,
)
from backend.ipfs_client import IpfsError


class AccessDeniedError(PermissionError):
    """Raised when access is denied or cannot be verified (fail-closed)."""


class StorageVerificationError(RuntimeError):
    """Raised when on-chain metadata verification or retrieval fails."""


class IntegrityMismatchError(ValueError):
    """Raised when SHA-256 of decrypted bytes does not match ImageRegistry.originalHash."""


@dataclass(frozen=True)
class UploadResult:
    image_id: int
    cid: str
    original_hash_hex: str
    tx_hash: str
    cold_path: Path
    encrypted_size_bytes: int


@dataclass(frozen=True)
class RetrievalResult:
    image_id: int
    cid: str
    source: str
    expected_hash_hex: str
    computed_hash_hex: str
    plaintext: bytes


def upload_and_register_image(
    original_bytes: bytes,
    owner_address: str,
    cold_dir: Path,
    keys_dir: Path,
    ipfs_add_fn: Callable[[bytes], str],
    register_fn: Callable[[str, str, bytes], tuple[int, str]],
    get_record_fn: Callable[[int], dict[str, Any]],
) -> UploadResult:
    """Encrypt once, store in IPFS + cold backup, register on-chain, and verify metadata."""
    original_hash = sha256_bytes(original_bytes)
    encrypted_bytes, aes_key = encrypt_image(original_bytes)

    # Persist encrypted bytes before sending the on-chain registration transaction.
    cid = ipfs_add_fn(encrypted_bytes)
    cold_path = save_cold_copy(cold_dir, cid, encrypted_bytes)

    image_id, tx_hash = register_fn(owner_address, cid, original_hash)
    record = get_record_fn(image_id)

    if (
        record["cid"] != cid
        or bytes(record["original_hash"]) != original_hash
        or record["owner"].lower() != owner_address.lower()
    ):
        raise StorageVerificationError("On-chain ImageRecord does not match uploaded metadata")

    # Key is stored locally outside Git/IPFS and never returned or logged.
    save_key(keys_dir, image_id, aes_key)

    return UploadResult(
        image_id=image_id,
        cid=cid,
        original_hash_hex="0x" + original_hash.hex(),
        tx_hash=tx_hash,
        cold_path=cold_path,
        encrypted_size_bytes=len(encrypted_bytes),
    )


def retrieve_and_verify_image(
    image_id: int,
    user_address: str,
    cold_dir: Path,
    keys_dir: Path,
    has_access_fn: Callable[[int, str], bool],
    get_record_fn: Callable[[int], dict[str, Any]],
    ipfs_cat_fn: Callable[[str], bytes],
) -> RetrievalResult:
    """Check permission fail-closed, fetch IPFS -> cold backup, decrypt AES-GCM, verify SHA-256."""
    try:
        allowed = bool(has_access_fn(image_id, user_address))
    except Exception as exc:
        raise AccessDeniedError(f"Access verification failed (fail-closed): {exc}") from exc

    if not allowed:
        raise AccessDeniedError(f"Access denied for user {user_address} on image {image_id}")

    record = get_record_fn(image_id)
    cid = str(record["cid"])
    expected_hash = bytes(record["original_hash"])

    source = "ipfs"
    try:
        encrypted_bytes = ipfs_cat_fn(cid)
    except IpfsError:
        try:
            encrypted_bytes = load_cold_copy(cold_dir, cid)
            source = "cold_storage"
        except OSError as exc:
            raise StorageVerificationError(
                f"Both IPFS and cold storage failed for CID {cid}: {exc}"
            ) from exc

    aes_key = load_key(keys_dir, image_id)
    plaintext = decrypt_image(encrypted_bytes, aes_key)
    computed_hash = sha256_bytes(plaintext)

    if not verify_sha256(plaintext, expected_hash):
        raise IntegrityMismatchError(
            f"SHA-256 mismatch for image {image_id}: "
            f"expected 0x{expected_hash.hex()}, got 0x{computed_hash.hex()}"
        )

    return RetrievalResult(
        image_id=image_id,
        cid=cid,
        source=source,
        expected_hash_hex="0x" + expected_hash.hex(),
        computed_hash_hex="0x" + computed_hash.hex(),
        plaintext=plaintext,
    )
