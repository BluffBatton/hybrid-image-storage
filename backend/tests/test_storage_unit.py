"""Unit tests for encryption, SHA-256 integrity, cold storage, and fail-closed flows."""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from backend.blockchain_client import BlockchainError
from backend.crypto_storage import (
    HEADER_AAD,
    KEY_SIZE,
    NONCE_SIZE,
    EncryptedFormatError,
    UnsafeStoragePathError,
    create_synthetic_png,
    decrypt_image,
    encrypt_image,
    load_cold_copy,
    load_key,
    save_cold_copy,
    save_key,
    sha256_bytes,
    verify_sha256,
)
from backend.image_flow import (
    AccessDeniedError,
    IntegrityMismatchError,
    StorageVerificationError,
    retrieve_and_verify_image,
    upload_and_register_image,
)
from backend.ipfs_client import IpfsError


def test_encrypt_decrypt_roundtrip_matches_original_bytes() -> None:
    original = create_synthetic_png()
    encrypted, key = encrypt_image(original)

    assert len(key) == KEY_SIZE
    assert encrypted.startswith(HEADER_AAD)
    assert encrypted != original
    assert decrypt_image(encrypted, key) == original


def test_random_keys_and_unique_nonces_are_generated() -> None:
    original = create_synthetic_png()
    enc1, key1 = encrypt_image(original)
    enc2, key2 = encrypt_image(original)

    nonce1 = enc1[len(HEADER_AAD) : len(HEADER_AAD) + NONCE_SIZE]
    nonce2 = enc2[len(HEADER_AAD) : len(HEADER_AAD) + NONCE_SIZE]

    assert key1 != key2
    assert nonce1 != nonce2

    # Same key still produces a fresh random 96-bit nonce
    enc3, _ = encrypt_image(original, key=key1)
    nonce3 = enc3[len(HEADER_AAD) : len(HEADER_AAD) + NONCE_SIZE]
    assert nonce3 != nonce1


def test_wrong_key_and_tampered_ciphertext_are_rejected() -> None:
    original = create_synthetic_png()
    encrypted, key = encrypt_image(original)
    _, wrong_key = encrypt_image(original)

    with pytest.raises(InvalidTag):
        decrypt_image(encrypted, wrong_key)

    tampered = bytearray(encrypted)
    tampered[-1] ^= 0x01
    with pytest.raises(InvalidTag):
        decrypt_image(bytes(tampered), key)

    bad_header = b"XXXX" + encrypted[4:]
    with pytest.raises(EncryptedFormatError):
        decrypt_image(bad_header, key)


def test_sha256_verification_passes_for_original_and_fails_for_tampered_copy() -> None:
    original = create_synthetic_png()
    expected = sha256_bytes(original)

    assert verify_sha256(original, expected) is True

    tampered = bytearray(original)
    tampered[0] ^= 0xFF
    assert verify_sha256(bytes(tampered), expected) is False


def test_cold_storage_saves_exact_bytes_and_blocks_path_traversal(tmp_path: Path) -> None:
    cold_dir = tmp_path / "cold"
    encrypted, _ = encrypt_image(create_synthetic_png())
    cid = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"

    saved_path = save_cold_copy(cold_dir, cid, encrypted)
    assert saved_path.parent == cold_dir.resolve()
    assert load_cold_copy(cold_dir, cid) == encrypted

    for unsafe_cid in ("../escape", "..\\escape", "a/b", "a\\b", "", ".."):
        with pytest.raises(UnsafeStoragePathError):
            save_cold_copy(cold_dir, unsafe_cid, encrypted)
        with pytest.raises(UnsafeStoragePathError):
            load_cold_copy(cold_dir, unsafe_cid)


def test_upload_aborts_before_onchain_registration_when_ipfs_unavailable(tmp_path: Path) -> None:
    register_called = False

    def failing_ipfs(_data: bytes) -> str:
        raise IpfsError("Kubo daemon offline")

    def register_stub(_owner: str, _cid: str, _h: bytes) -> tuple[int, str]:
        nonlocal register_called
        register_called = True
        return 1, "0xabc"

    with pytest.raises(IpfsError):
        upload_and_register_image(
            original_bytes=create_synthetic_png(),
            owner_address="0x0000000000000000000000000000000000000001",
            cold_dir=tmp_path / "cold",
            keys_dir=tmp_path / "keys",
            ipfs_add_fn=failing_ipfs,
            register_fn=register_stub,
            get_record_fn=lambda _id: {},
        )

    assert register_called is False
    assert not (tmp_path / "keys").exists()


def test_upload_handles_failed_registration_transaction_without_saving_key(tmp_path: Path) -> None:
    def failing_register(_owner: str, _cid: str, _h: bytes) -> tuple[int, str]:
        raise BlockchainError("Transaction reverted with status=0")

    with pytest.raises(BlockchainError):
        upload_and_register_image(
            original_bytes=create_synthetic_png(),
            owner_address="0x0000000000000000000000000000000000000001",
            cold_dir=tmp_path / "cold",
            keys_dir=tmp_path / "keys",
            ipfs_add_fn=lambda _data: "bafytestcid12345",
            register_fn=failing_register,
            get_record_fn=lambda _id: {},
        )

    assert not (tmp_path / "keys").exists()


def test_retrieve_falls_back_to_cold_storage_when_ipfs_unavailable(tmp_path: Path) -> None:
    cold_dir = tmp_path / "cold"
    keys_dir = tmp_path / "keys"
    original = create_synthetic_png()
    expected_hash = sha256_bytes(original)
    encrypted, key = encrypt_image(original)
    cid = "bafyfallbackcid001"

    save_cold_copy(cold_dir, cid, encrypted)
    save_key(keys_dir, 1, key)

    result = retrieve_and_verify_image(
        image_id=1,
        user_address="0x0000000000000000000000000000000000000002",
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda _id, _user: True,
        get_record_fn=lambda _id: {"cid": cid, "original_hash": expected_hash},
        ipfs_cat_fn=lambda _cid: (_ for _ in ()).throw(IpfsError("Kubo timeout")),
    )

    assert result.source == "cold_storage"
    assert result.plaintext == original
    assert result.computed_hash_hex == result.expected_hash_hex


def test_retrieve_denies_when_access_false_or_check_errors_fail_closed(tmp_path: Path) -> None:
    record_called = False

    def should_not_read_record(_id: int) -> dict:
        nonlocal record_called
        record_called = True
        return {}

    with pytest.raises(AccessDeniedError):
        retrieve_and_verify_image(
            image_id=1,
            user_address="0x0000000000000000000000000000000000000002",
            cold_dir=tmp_path / "cold",
            keys_dir=tmp_path / "keys",
            has_access_fn=lambda _id, _user: False,
            get_record_fn=should_not_read_record,
            ipfs_cat_fn=lambda _cid: b"",
        )

    with pytest.raises(AccessDeniedError):
        retrieve_and_verify_image(
            image_id=1,
            user_address="0x0000000000000000000000000000000000000002",
            cold_dir=tmp_path / "cold",
            keys_dir=tmp_path / "keys",
            has_access_fn=lambda _id, _user: (_ for _ in ()).throw(
                BlockchainError("RPC unreachable")
            ),
            get_record_fn=should_not_read_record,
            ipfs_cat_fn=lambda _cid: b"",
        )

    assert record_called is False


def test_retrieve_raises_integrity_mismatch_if_onchain_hash_differs(tmp_path: Path) -> None:
    cold_dir = tmp_path / "cold"
    keys_dir = tmp_path / "keys"
    original = create_synthetic_png()
    encrypted, key = encrypt_image(original)
    cid = "bafymismatchcid001"
    wrong_onchain_hash = sha256_bytes(b"different-original-file")

    save_cold_copy(cold_dir, cid, encrypted)
    save_key(keys_dir, 1, key)

    with pytest.raises(IntegrityMismatchError):
        retrieve_and_verify_image(
            image_id=1,
            user_address="0x0000000000000000000000000000000000000002",
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda _id, _user: True,
            get_record_fn=lambda _id: {"cid": cid, "original_hash": wrong_onchain_hash},
            ipfs_cat_fn=lambda _cid: encrypted,
        )


def test_retrieve_raises_storage_error_when_both_ipfs_and_cold_fail(tmp_path: Path) -> None:
    original = create_synthetic_png()
    expected_hash = sha256_bytes(original)

    with pytest.raises(StorageVerificationError):
        retrieve_and_verify_image(
            image_id=1,
            user_address="0x0000000000000000000000000000000000000002",
            cold_dir=tmp_path / "cold",
            keys_dir=tmp_path / "keys",
            has_access_fn=lambda _id, _user: True,
            get_record_fn=lambda _id: {"cid": "bafymissingcid", "original_hash": expected_hash},
            ipfs_cat_fn=lambda _cid: (_ for _ in ()).throw(IpfsError("Kubo down")),
        )


def test_key_storage_roundtrip(tmp_path: Path) -> None:
    keys_dir = tmp_path / "keys"
    _, key = encrypt_image(create_synthetic_png())
    save_key(keys_dir, 7, key)
    assert load_key(keys_dir, 7) == key
