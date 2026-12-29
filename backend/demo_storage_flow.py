"""Lab 2 end-to-end demonstration: IPFS Kubo + AES-256-GCM + SHA-256 + Ethereum.

Uses controlled local Hardhat accounts for educational demonstration only.
Does NOT implement server-side wallet signature authentication (planned for LR 3-4).
"""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.exceptions import InvalidTag

from backend.blockchain_client import (
    buy_access,
    check_access,
    get_image_record,
    load_deployment,
    register_image_on_chain,
    revoke_access,
    set_contract_paused,
    set_sale,
    suspend_image,
    activate_image,
)
from backend.crypto_storage import (
    create_synthetic_png,
    decrypt_image,
    load_cold_copy,
    load_key,
    sha256_hex,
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


def run_demo() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    deployment_path = repo_root / "runtime" / "local-deployment.json"
    cold_dir = Path(os.getenv("COLD_STORAGE_DIR", str(repo_root / "runtime" / "cold")))
    keys_dir = Path(os.getenv("FILE_KEYS_DIR", str(repo_root / "runtime" / "keys")))
    ipfs_url = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
    rpc_url = os.getenv("ETHEREUM_RPC_URL")

    ctx = load_deployment(deployment_path, repo_root, rpc_url=rpc_url)
    kubo_ver = ipfs_version(ipfs_url)

    owner = ctx.accounts["owner"]
    buyer = ctx.accounts["buyer"]
    pauser = ctx.accounts["pauser"]

    original_png = create_synthetic_png()
    print("=== Lab 2 Off-Chain Storage & Integrity Demonstration ===")
    print(f"IPFS Kubo version : {kubo_ver} ({ipfs_url})")
    print(f"Ethereum chainId  : {ctx.chain_id}")
    print(f"ImageRegistry     : {ctx.image_registry.address}")
    print(f"AccessPayment     : {ctx.access_payment.address}")
    print("Note              : Controlled local Hardhat test accounts (no server wallet auth)\n")

    # 1. Encrypt once, upload to IPFS (pin) + cold storage, register on ImageRegistry
    upload = upload_and_register_image(
        original_bytes=original_png,
        owner_address=owner,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=ipfs_url),
        register_fn=lambda addr, cid, h: register_image_on_chain(ctx, addr, cid, h),
        get_record_fn=lambda img_id: get_image_record(ctx, img_id),
    )

    pinned = ipfs_is_pinned(upload.cid, api_url=ipfs_url)
    ipfs_enc = ipfs_cat(upload.cid, api_url=ipfs_url)
    cold_enc = load_cold_copy(cold_dir, upload.cid)
    assert ipfs_enc == cold_enc, "Cold backup bytes must match IPFS encrypted object"

    print(f"Registered imageId: {upload.image_id}")
    print(f"IPFS CID (enc)    : {upload.cid} (pinned={pinned})")
    print(f"Cold backup match : {ipfs_enc == cold_enc} ({upload.encrypted_size_bytes} bytes)")
    print(f"On-chain SHA-256  : {upload.original_hash_hex}")
    print(f"Register txHash   : {upload.tx_hash}\n")

    # 2. Access control: unauthorized buyer is denied before purchase
    try:
        retrieve_and_verify_image(
            image_id=upload.image_id,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img_id, user: check_access(ctx, img_id, user),
            get_record_fn=lambda img_id: get_image_record(ctx, img_id),
            ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=ipfs_url),
        )
        raise AssertionError("Unauthorized buyer must be denied")
    except AccessDeniedError:
        print("Access check (before purchase) : DENIED (expected)")

    # 3. Enable sale and purchase access on AccessPayment
    price_wei = ctx.w3.to_wei("0.05", "ether")
    deadline = int(ctx.w3.eth.get_block("latest")["timestamp"]) + 3600
    set_sale(ctx, owner, upload.image_id, price_wei, True)
    buy_access(ctx, buyer, upload.image_id, price_wei, deadline)
    print("AccessPurchase    : CONFIRMED (buyer granted access)\n")

    # 4. Case A: Original file retrieval + AES-GCM decrypt + SHA-256 verification
    result_a = retrieve_and_verify_image(
        image_id=upload.image_id,
        user_address=buyer,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img_id, user: check_access(ctx, img_id, user),
        get_record_fn=lambda img_id: get_image_record(ctx, img_id),
        ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=ipfs_url),
    )
    assert result_a.plaintext == original_png
    print("--- Integrity Check: Case A (Original File) ---")
    print(f"imageId           : {result_a.image_id}")
    print(f"CID               : {result_a.cid} (source={result_a.source})")
    print(f"Reference SHA-256 : {result_a.expected_hash_hex}")
    print(f"Computed  SHA-256 : {result_a.computed_hash_hex}")
    print("Result            : PASS (MATCH)\n")

    # 5. Case B: Tampered copy of original image compared against on-chain originalHash
    tampered_copy = bytearray(result_a.plaintext)
    tampered_copy[-1] ^= 0x01
    tampered_bytes = bytes(tampered_copy)
    onchain_hash = get_image_record(ctx, upload.image_id)["original_hash"]
    tampered_match = verify_sha256(tampered_bytes, onchain_hash)
    assert not tampered_match
    print("--- Integrity Check: Case B (Tampered File Copy) ---")
    print(f"imageId           : {upload.image_id}")
    print(f"CID               : {upload.cid}")
    print(f"Reference SHA-256 : 0x{onchain_hash.hex()}")
    print(f"Computed  SHA-256 : {sha256_hex(tampered_bytes)}")
    print("Result            : FAIL (MISMATCH detected)\n")

    # 6. Case C: Tampered encrypted bytes detected via AES-GCM InvalidTag
    tampered_enc = bytearray(ipfs_enc)
    tampered_enc[-1] ^= 0xFF
    try:
        decrypt_image(bytes(tampered_enc), load_key(keys_dir, upload.image_id))
        raise AssertionError("Tampered ciphertext must raise InvalidTag")
    except InvalidTag:
        print("AES-GCM tamper check           : PASS (InvalidTag detected)")

    # 7. Cold storage fallback when IPFS is unavailable
    def failing_ipfs(_cid: str) -> bytes:
        raise IpfsError("Simulated IPFS unavailability")

    fallback_res = retrieve_and_verify_image(
        image_id=upload.image_id,
        user_address=buyer,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img_id, user: check_access(ctx, img_id, user),
        get_record_fn=lambda img_id: get_image_record(ctx, img_id),
        ipfs_cat_fn=failing_ipfs,
    )
    assert fallback_res.source == "cold_storage" and fallback_res.plaintext == original_png
    print("Cold storage fallback          : PASS (source=cold_storage, SHA-256 MATCH)")

    # 8. Suspended, Paused, and Revoked fail-closed access checks
    suspend_image(ctx, owner, upload.image_id)
    assert not check_access(ctx, upload.image_id, buyer)
    activate_image(ctx, owner, upload.image_id)
    assert check_access(ctx, upload.image_id, buyer)

    set_contract_paused(ctx, ctx.access_payment, pauser, True)
    assert not check_access(ctx, upload.image_id, buyer)
    set_contract_paused(ctx, ctx.access_payment, pauser, False)
    assert check_access(ctx, upload.image_id, buyer)

    revoke_access(ctx, owner, upload.image_id, buyer)
    assert not check_access(ctx, upload.image_id, buyer)
    print("Suspended / Pause / Revoke     : PASS (fail-closed enforced)")


if __name__ == "__main__":
    run_demo()
