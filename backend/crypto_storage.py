"""AES-256-GCM encryption, SHA-256 integrity hashing, and path-safe local storage.

Encrypted binary object format (created once and stored identically in IPFS and cold storage):
    [0:4]   MAGIC          = b"HIMG" (4 bytes)
    [4:5]   FORMAT_VERSION = 0x01    (1 byte)
    [5:17]  NONCE          = 12 random bytes (96-bit AES-GCM nonce)
    [17:]   CIPHERTEXT_TAG = AES-256-GCM ciphertext concatenated with 16-byte authentication tag
Associated authenticated data (AAD) = MAGIC || FORMAT_VERSION.

Prototype limitation: keys are stored in a gitignored local directory with no KMS/HSM.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import struct
import zlib
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"HIMG"
FORMAT_VERSION = 1
HEADER_AAD = MAGIC + bytes([FORMAT_VERSION])
KEY_SIZE = 32
NONCE_SIZE = 12
GCM_TAG_SIZE = 16
MIN_ENCRYPTED_SIZE = len(HEADER_AAD) + NONCE_SIZE + GCM_TAG_SIZE

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class EncryptedFormatError(ValueError):
    """Raised when an encrypted payload does not match the documented binary format."""


class UnsafeStoragePathError(ValueError):
    """Raised when a storage identifier attempts path traversal or leaves the base directory."""


def sha256_bytes(data: bytes) -> bytes:
    """Compute the raw 32-byte SHA-256 digest of data."""
    return hashlib.sha256(data).digest()


def sha256_hex(data: bytes) -> str:
    """Compute the lowercase 0x-prefixed hex SHA-256 digest of data."""
    return "0x" + hashlib.sha256(data).hexdigest()


def check_sha256(data: bytes, expected_hash: bytes) -> tuple[bytes, bool]:
    """Return the digest and its constant-time comparison for delivery diagnostics."""
    if len(expected_hash) != 32:
        raise ValueError("expected_hash must be exactly 32 bytes")
    digest = sha256_bytes(data)
    return digest, hmac.compare_digest(digest, expected_hash)


def verify_sha256(data: bytes, expected_hash: bytes) -> bool:
    """Compare SHA-256(data) against expected_hash in constant time."""
    return check_sha256(data, expected_hash)[1]


def generate_aes_key() -> bytes:
    """Generate a cryptographically secure random 256-bit AES key."""
    return os.urandom(KEY_SIZE)


def encrypt_image(plaintext: bytes, key: bytes | None = None) -> tuple[bytes, bytes]:
    """Encrypt image bytes with AES-256-GCM using a unique random 96-bit nonce.

    Returns (encrypted_blob, key). Generates a fresh 256-bit key if none is provided.
    """
    if not plaintext:
        raise ValueError("plaintext must not be empty")
    active_key = generate_aes_key() if key is None else key
    if len(active_key) != KEY_SIZE:
        raise ValueError(f"AES-256 key must be {KEY_SIZE} bytes")

    nonce = os.urandom(NONCE_SIZE)
    ciphertext_and_tag = AESGCM(active_key).encrypt(nonce, plaintext, HEADER_AAD)
    return HEADER_AAD + nonce + ciphertext_and_tag, active_key


def decrypt_image(encrypted_blob: bytes, key: bytes) -> bytes:
    """Validate container header and decrypt AES-256-GCM encrypted_blob.

    Raises cryptography.exceptions.InvalidTag if key is wrong or ciphertext/tag is tampered.
    """
    if len(key) != KEY_SIZE:
        raise ValueError(f"AES-256 key must be {KEY_SIZE} bytes")
    if len(encrypted_blob) < MIN_ENCRYPTED_SIZE:
        raise EncryptedFormatError("Encrypted payload is shorter than minimum container size")
    if encrypted_blob[: len(HEADER_AAD)] != HEADER_AAD:
        raise EncryptedFormatError("Invalid encrypted container header or unsupported version")

    nonce_start = len(HEADER_AAD)
    nonce_end = nonce_start + NONCE_SIZE
    nonce = encrypted_blob[nonce_start:nonce_end]
    ciphertext_and_tag = encrypted_blob[nonce_end:]
    return AESGCM(key).decrypt(nonce, ciphertext_and_tag, HEADER_AAD)


def _safe_child_path(base_dir: Path, name: str, suffix: str) -> Path:
    """Resolve a child file path strictly inside base_dir, blocking path traversal."""
    if not name or not _SAFE_NAME_RE.fullmatch(name) or name in {".", ".."}:
        raise UnsafeStoragePathError(f"Unsafe storage identifier: {name!r}")

    resolved_base = base_dir.resolve()
    candidate = (resolved_base / f"{name}{suffix}").resolve()
    if not candidate.is_relative_to(resolved_base) or candidate.parent != resolved_base:
        raise UnsafeStoragePathError(f"Resolved path escapes base directory: {candidate}")
    return candidate


def save_cold_copy(cold_dir: Path, cid: str, encrypted_bytes: bytes) -> Path:
    """Persist encrypted image bytes in the local cold storage directory."""
    if not encrypted_bytes:
        raise ValueError("encrypted_bytes must not be empty")
    cold_dir.mkdir(parents=True, exist_ok=True)
    target = _safe_child_path(cold_dir, cid, ".enc")
    target.write_bytes(encrypted_bytes)
    return target


def load_cold_copy(cold_dir: Path, cid: str) -> bytes:
    """Read encrypted image bytes from local cold storage."""
    target = _safe_child_path(cold_dir, cid, ".enc")
    if not target.is_file():
        raise FileNotFoundError(f"Cold backup not found for CID: {cid}")
    return target.read_bytes()


def save_key(keys_dir: Path, image_id: int, key: bytes) -> Path:
    """Persist a 32-byte AES key in the local key directory (outside Git and IPFS)."""
    if image_id <= 0:
        raise ValueError("image_id must be positive")
    if len(key) != KEY_SIZE:
        raise ValueError(f"AES-256 key must be {KEY_SIZE} bytes")
    keys_dir.mkdir(parents=True, exist_ok=True)
    target = _safe_child_path(keys_dir, f"image_{image_id}", ".key")
    target.write_bytes(key)
    return target


def load_key(keys_dir: Path, image_id: int) -> bytes:
    """Read a 32-byte AES key from the local key directory."""
    if image_id <= 0:
        raise ValueError("image_id must be positive")
    target = _safe_child_path(keys_dir, f"image_{image_id}", ".key")
    if not target.is_file():
        raise FileNotFoundError(f"Encryption key not found for image_id={image_id}")
    key = target.read_bytes()
    if len(key) != KEY_SIZE:
        raise ValueError(f"Corrupted key length for image_id={image_id}")
    return key


def create_synthetic_png(variant: int = 0) -> bytes:
    """Generate a small deterministic synthetic 4x4 RGBA PNG image with no personal data."""
    if variant < 0 or variant > 255:
        raise ValueError("variant must be in range 0..255")

    def chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    width, height = 4, 4
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    rows = []
    for y in range(height):
        row = bytearray([0])  # filter type 0
        for x in range(width):
            r = (40 + x * 50 + variant * 17) % 256
            g = (80 + y * 45 + variant * 29) % 256
            b = (200 - x * 30 + variant * 43) % 256
            row.extend((r, g, b, 255))
        rows.append(bytes(row))
    idat = zlib.compress(b"".join(rows), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )
