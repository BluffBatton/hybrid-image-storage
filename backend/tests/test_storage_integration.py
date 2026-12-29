"""Real integration tests against live native IPFS Kubo and local Hardhat Network.

Requires:
  - IPFS Kubo daemon listening at IPFS_API_URL (default http://127.0.0.1:5001/api/v0)
  - Hardhat local node at ETHEREUM_RPC_URL (default http://127.0.0.1:8545)
  - Deployed contracts config at runtime/local-deployment.json
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from backend.blockchain_client import (
    activate_image,
    buy_access,
    check_access,
    get_image_record,
    load_deployment,
    register_image_on_chain,
    revoke_access,
    set_contract_paused,
    set_sale,
    suspend_image,
)
from backend.crypto_storage import (
    create_synthetic_png,
    decrypt_image,
    load_cold_copy,
    load_key,
    verify_sha256,
)
from backend.image_flow import (
    AccessDeniedError,
    retrieve_and_verify_image,
    upload_and_register_image,
)
from backend.ipfs_client import (
    DEFAULT_IPFS_API_URL,
    IpfsError,
    ipfs_add_and_pin,
    ipfs_cat,
    ipfs_is_pinned,
    ipfs_version,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEPLOYMENT_PATH = REPO_ROOT / "runtime" / "local-deployment.json"
IPFS_URL = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
RPC_URL = os.getenv("ETHEREUM_RPC_URL")


@pytest.fixture(scope="module")
def live_ctx():
    assert ipfs_version(IPFS_URL) == "0.43.1"
    return load_deployment(DEPLOYMENT_PATH, REPO_ROOT, rpc_url=RPC_URL)


def test_integration_kubo_add_pin_cat_and_cold_storage_identity(live_ctx, tmp_path: Path) -> None:
    original = create_synthetic_png()
    cold_dir = tmp_path / "cold"
    keys_dir = tmp_path / "keys"
    owner = live_ctx.accounts["owner"]

    upload = upload_and_register_image(
        original_bytes=original,
        owner_address=owner,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL),
        register_fn=lambda addr, cid, h: register_image_on_chain(live_ctx, addr, cid, h),
        get_record_fn=lambda img_id: get_image_record(live_ctx, img_id),
    )

    assert upload.image_id >= 1
    assert ipfs_is_pinned(upload.cid, api_url=IPFS_URL) is True
    ipfs_bytes = ipfs_cat(upload.cid, api_url=IPFS_URL)
    cold_bytes = load_cold_copy(cold_dir, upload.cid)
    assert ipfs_bytes == cold_bytes
    assert ipfs_bytes != original


def test_integration_access_control_integrity_and_cold_fallback(live_ctx, tmp_path: Path) -> None:
    original = create_synthetic_png()
    cold_dir = tmp_path / "cold"
    keys_dir = tmp_path / "keys"
    owner = live_ctx.accounts["owner"]
    buyer = live_ctx.accounts["buyer"]
    pauser = live_ctx.accounts["pauser"]

    upload = upload_and_register_image(
        original_bytes=original,
        owner_address=owner,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL),
        register_fn=lambda addr, cid, h: register_image_on_chain(live_ctx, addr, cid, h),
        get_record_fn=lambda img_id: get_image_record(live_ctx, img_id),
    )

    # Buyer denied before purchase
    with pytest.raises(AccessDeniedError):
        retrieve_and_verify_image(
            image_id=upload.image_id,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img_id, user: check_access(live_ctx, img_id, user),
            get_record_fn=lambda img_id: get_image_record(live_ctx, img_id),
            ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=IPFS_URL),
        )

    # Enable sale & purchase access
    price_wei = live_ctx.w3.to_wei("0.02", "ether")
    deadline = int(live_ctx.w3.eth.get_block("latest")["timestamp"]) + 3600
    set_sale(live_ctx, owner, upload.image_id, price_wei, True)
    buy_access(live_ctx, buyer, upload.image_id, price_wei, deadline)

    # Case A: Original file retrieval from live IPFS passes SHA-256 against ImageRegistry
    res = retrieve_and_verify_image(
        image_id=upload.image_id,
        user_address=buyer,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img_id, user: check_access(live_ctx, img_id, user),
        get_record_fn=lambda img_id: get_image_record(live_ctx, img_id),
        ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=IPFS_URL),
    )
    assert res.source == "ipfs"
    assert res.plaintext == original
    assert res.computed_hash_hex == res.expected_hash_hex

    # Case B: Tampered copy of original image fails SHA-256 against on-chain originalHash
    tampered_copy = bytearray(res.plaintext)
    tampered_copy[-1] ^= 0x01
    onchain_hash = get_image_record(live_ctx, upload.image_id)["original_hash"]
    assert verify_sha256(bytes(tampered_copy), onchain_hash) is False

    # Case C: Tampered encrypted bytes detected via AES-GCM InvalidTag
    tampered_cipher = bytearray(ipfs_cat(upload.cid, api_url=IPFS_URL))
    tampered_cipher[-1] ^= 0xFF
    with pytest.raises(InvalidTag):
        decrypt_image(bytes(tampered_cipher), load_key(keys_dir, upload.image_id))

    # Cold storage fallback when IPFS fails
    fallback = retrieve_and_verify_image(
        image_id=upload.image_id,
        user_address=buyer,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img_id, user: check_access(live_ctx, img_id, user),
        get_record_fn=lambda img_id: get_image_record(live_ctx, img_id),
        ipfs_cat_fn=lambda _cid: (_ for _ in ()).throw(IpfsError("Simulated IPFS outage")),
    )
    assert fallback.source == "cold_storage"
    assert fallback.plaintext == original

    # Suspended, AccessPayment pause, ImageRegistry pause, and revokeAccess enforce fail-closed
    suspend_image(live_ctx, owner, upload.image_id)
    assert check_access(live_ctx, upload.image_id, buyer) is False
    activate_image(live_ctx, owner, upload.image_id)
    assert check_access(live_ctx, upload.image_id, buyer) is True

    set_contract_paused(live_ctx, live_ctx.access_payment, pauser, True)
    assert check_access(live_ctx, upload.image_id, buyer) is False
    set_contract_paused(live_ctx, live_ctx.access_payment, pauser, False)

    set_contract_paused(live_ctx, live_ctx.image_registry, pauser, True)
    assert check_access(live_ctx, upload.image_id, buyer) is False
    set_contract_paused(live_ctx, live_ctx.image_registry, pauser, False)

    revoke_access(live_ctx, owner, upload.image_id, buyer)
    assert check_access(live_ctx, upload.image_id, buyer) is False
