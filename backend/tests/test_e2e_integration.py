"""End-to-end 19-step system test and negative integration matrix against live Kubo and Hardhat."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from backend.blockchain_client import (
    BlockchainError,
    activate_image,
    buy_access,
    check_access,
    get_active_oracle,
    get_audit_record,
    get_image_record,
    get_payment_balance,
    load_deployment,
    publish_audit_on_chain,
    register_image_on_chain,
    replace_oracle_on_chain,
    revoke_access,
    set_contract_paused,
    set_sale,
    suspend_image,
    withdraw_funds,
)
from backend.crypto_storage import (
    EncryptedFormatError,
    create_synthetic_png,
    decrypt_image,
    load_cold_copy,
    load_key,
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
from backend.ipfs_client import (
    DEFAULT_IPFS_API_URL,
    ipfs_add_and_pin,
    ipfs_cat,
    ipfs_is_pinned,
    ipfs_version,
)
from oracle.mock_oracle import (
    MOCK_MODEL_VERSION,
    build_and_save_mock_artifacts,
    encode_model_version,
    extract_dataset_input_features,
    publish_mock_audit,
    verify_published_report,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEPLOYMENT_PATH = REPO_ROOT / "runtime" / "local-deployment.json"
FEATURES_CSV = REPO_ROOT / "data" / "processed" / "daily_features.csv"
IPFS_URL = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
RPC_URL = os.getenv("ETHEREUM_RPC_URL")
DEAD_PORT_URL = "http://127.0.0.1:1"


@pytest.fixture(scope="module")
def e2e_ctx():
    assert ipfs_version(IPFS_URL) == "0.43.1"
    return load_deployment(DEPLOYMENT_PATH, REPO_ROOT, rpc_url=RPC_URL)


def test_e2e_full_19_step_main_scenario(e2e_ctx, tmp_path: Path) -> None:
    """Verify the complete 19-step end-to-end flow on live IPFS Kubo and Hardhat Network."""
    # Step 1: Verify all three deployed contracts on live chain
    assert e2e_ctx.chain_id == 31337
    assert e2e_ctx.w3.eth.get_code(e2e_ctx.image_registry.address)
    assert e2e_ctx.w3.eth.get_code(e2e_ctx.access_payment.address)
    assert e2e_ctx.w3.eth.get_code(e2e_ctx.cache_audit_registry.address)

    owner = e2e_ctx.accounts["owner"]
    buyer = e2e_ctx.accounts["buyer"]
    oracle = get_active_oracle(e2e_ctx)
    cold_dir = tmp_path / "cold"
    keys_dir = tmp_path / "keys"
    oracle_dir = tmp_path / "oracle"

    # Steps 2-6: Synthetic image -> SHA-256 -> AES-256-GCM -> IPFS + cold -> registerImage
    original_png = create_synthetic_png()
    expected_sha256 = sha256_bytes(original_png)
    upload = upload_and_register_image(
        original_bytes=original_png,
        owner_address=owner,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL),
        register_fn=lambda addr, cid, h: register_image_on_chain(e2e_ctx, addr, cid, h),
        get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
    )
    assert upload.original_hash_hex == "0x" + expected_sha256.hex()
    assert ipfs_is_pinned(upload.cid, api_url=IPFS_URL) is True
    assert ipfs_cat(upload.cid, api_url=IPFS_URL) == load_cold_copy(cold_dir, upload.cid)

    # Step 7: Owner sets sale price
    price_wei = e2e_ctx.w3.to_wei("0.05", "ether")
    set_sale(e2e_ctx, owner, upload.image_id, price_wei, True)

    # Step 8: Unauthorized buyer is rejected before purchase (IPFS and key never touched)
    ipfs_reads = 0

    def counting_ipfs_cat(cid: str) -> bytes:
        nonlocal ipfs_reads
        ipfs_reads += 1
        return ipfs_cat(cid, api_url=IPFS_URL)

    with pytest.raises(AccessDeniedError):
        retrieve_and_verify_image(
            image_id=upload.image_id,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
            get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
            ipfs_cat_fn=counting_ipfs_cat,
        )
    assert ipfs_reads == 0

    # Step 9: Buyer purchases access
    deadline = int(e2e_ctx.w3.eth.get_block("latest")["timestamp"]) + 3600
    balance_before_sale = get_payment_balance(e2e_ctx, owner)
    buy_access(e2e_ctx, buyer, upload.image_id, price_wei, deadline)
    assert get_payment_balance(e2e_ctx, owner) == balance_before_sale + price_wei

    # Steps 10-12: Fetch from IPFS, decrypt AES-256-GCM, verify SHA-256 integrity
    retrieved = retrieve_and_verify_image(
        image_id=upload.image_id,
        user_address=buyer,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
        get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
        ipfs_cat_fn=counting_ipfs_cat,
    )
    assert ipfs_reads == 1
    assert retrieved.source == "ipfs"
    assert retrieved.plaintext == original_png
    assert retrieved.computed_hash_hex == upload.original_hash_hex

    # Steps 13-16: Mock Oracle forecast -> IPFS JSON report -> publishAudit -> verify hashes & fields
    input_payload = extract_dataset_input_features(
        FEATURES_CSV,
        dataset_image_id=783,
        forecast_date="2026-10-09",
        onchain_image_id=upload.image_id,
    )
    in_file, in_hash, rep_file, rep_hash, rep_obj = build_and_save_mock_artifacts(
        input_payload, oracle_dir, model_version=MOCK_MODEL_VERSION
    )
    pub = publish_mock_audit(
        ctx=e2e_ctx,
        oracle_address=oracle,
        input_file=in_file,
        input_hash=in_hash,
        report_file=rep_file,
        report_hash=rep_hash,
        report_payload=rep_obj,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL, filename=rep_file.name),
    )
    ok, _, rec = verify_published_report(
        ctx=e2e_ctx,
        audit_id=pub.audit_id,
        ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=IPFS_URL),
        input_file=in_file,
    )
    assert ok is True
    assert rec["image_id"] == upload.image_id
    assert rec["oracle"].lower() == oracle.lower()

    # Step 17: Owner withdraws earned ETH
    owner_eth_before = int(e2e_ctx.w3.eth.get_balance(owner))
    withdraw_tx_hash = withdraw_funds(e2e_ctx, owner, price_wei)
    withdraw_receipt = e2e_ctx.w3.eth.get_transaction_receipt(withdraw_tx_hash)
    gas_cost = int(withdraw_receipt["gasUsed"]) * int(withdraw_receipt["effectiveGasPrice"])
    assert int(e2e_ctx.w3.eth.get_balance(owner)) == owner_eth_before + price_wei - gas_cost
    assert get_payment_balance(e2e_ctx, owner) == balance_before_sale

    # Steps 18-19: Owner revokes buyer access -> repeated retrieval denied without file/key leak
    revoke_access(e2e_ctx, owner, upload.image_id, buyer)
    with pytest.raises(AccessDeniedError):
        retrieve_and_verify_image(
            image_id=upload.image_id,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
            get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
            ipfs_cat_fn=counting_ipfs_cat,
        )
    assert ipfs_reads == 1


def test_e2e_negative_integration_matrix(e2e_ctx, tmp_path: Path) -> None:
    """Verify isolated fail-closed negative scenarios with zero key or plaintext leakage."""
    owner = e2e_ctx.accounts["owner"]
    buyer = e2e_ctx.accounts["buyer"]
    admin = e2e_ctx.accounts["admin"]
    pauser = e2e_ctx.accounts["pauser"]
    oracle = get_active_oracle(e2e_ctx)
    alt_oracle = e2e_ctx.accounts["deployer"]

    cold_dir = tmp_path / "cold"
    keys_dir = tmp_path / "keys"
    oracle_dir = tmp_path / "oracle"

    # Prepare an isolated active image with purchased access for buyer
    original = create_synthetic_png() + b"-neg-matrix"
    upload = upload_and_register_image(
        original_bytes=original,
        owner_address=owner,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL),
        register_fn=lambda addr, cid, h: register_image_on_chain(e2e_ctx, addr, cid, h),
        get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
    )
    price_wei = e2e_ctx.w3.to_wei("0.01", "ether")
    deadline = int(e2e_ctx.w3.eth.get_block("latest")["timestamp"]) + 3600
    set_sale(e2e_ctx, owner, upload.image_id, price_wei, True)
    buy_access(e2e_ctx, buyer, upload.image_id, price_wei, deadline)

    leaks_checked = 0

    def forbidden_ipfs_cat(_cid: str) -> bytes:
        nonlocal leaks_checked
        leaks_checked += 1
        return b""

    # 1. Unregistered image
    with pytest.raises(AccessDeniedError):
        retrieve_and_verify_image(
            image_id=999_999,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
            get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
            ipfs_cat_fn=forbidden_ipfs_cat,
        )
    with pytest.raises(BlockchainError):
        get_image_record(e2e_ctx, 999_999)

    # 2. Suspended image + 3. ImageRegistry paused + 4. AccessPayment paused
    suspend_image(e2e_ctx, owner, upload.image_id)
    try:
        with pytest.raises(AccessDeniedError):
            retrieve_and_verify_image(
                image_id=upload.image_id,
                user_address=buyer,
                cold_dir=cold_dir,
                keys_dir=keys_dir,
                has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
                get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
                ipfs_cat_fn=forbidden_ipfs_cat,
            )
    finally:
        activate_image(e2e_ctx, owner, upload.image_id)

    for contract in (e2e_ctx.image_registry, e2e_ctx.access_payment):
        set_contract_paused(e2e_ctx, contract, pauser, True)
        try:
            with pytest.raises(AccessDeniedError):
                retrieve_and_verify_image(
                    image_id=upload.image_id,
                    user_address=buyer,
                    cold_dir=cold_dir,
                    keys_dir=keys_dir,
                    has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
                    get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
                    ipfs_cat_fn=forbidden_ipfs_cat,
                )
        finally:
            set_contract_paused(e2e_ctx, contract, pauser, False)

    # 5. RPC unreachable -> load_deployment fails and retrieve fails closed
    with pytest.raises(BlockchainError):
        load_deployment(DEPLOYMENT_PATH, REPO_ROOT, rpc_url=DEAD_PORT_URL, timeout=1.0)
    with pytest.raises(AccessDeniedError):
        retrieve_and_verify_image(
            image_id=upload.image_id,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda _id, _u: (_ for _ in ()).throw(BlockchainError("RPC down")),
            get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
            ipfs_cat_fn=forbidden_ipfs_cat,
        )
    assert leaks_checked == 0

    # 6. IPFS unreachable -> fallback succeeds with cold copy; fails cleanly without cold copy
    fallback = retrieve_and_verify_image(
        image_id=upload.image_id,
        user_address=buyer,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
        get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
        ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=f"{DEAD_PORT_URL}/api/v0", timeout=1.0),
    )
    assert fallback.source == "cold_storage"
    assert fallback.plaintext == original

    with pytest.raises(StorageVerificationError):
        retrieve_and_verify_image(
            image_id=upload.image_id,
            user_address=buyer,
            cold_dir=tmp_path / "empty_cold",
            keys_dir=keys_dir,
            has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
            get_record_fn=lambda img_id: get_image_record(e2e_ctx, img_id),
            ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=f"{DEAD_PORT_URL}/api/v0", timeout=1.0),
        )

    # 7. Corrupted encrypted bytes (header and ciphertext) + 8. SHA-256 original mismatch
    live_enc = ipfs_cat(upload.cid, api_url=IPFS_URL)
    with pytest.raises(InvalidTag):
        decrypt_image(live_enc[:-1] + bytes([live_enc[-1] ^ 0xFF]), load_key(keys_dir, upload.image_id))
    with pytest.raises(EncryptedFormatError):
        decrypt_image(b"NOPE" + live_enc[4:], load_key(keys_dir, upload.image_id))

    with pytest.raises(IntegrityMismatchError):
        retrieve_and_verify_image(
            image_id=upload.image_id,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img_id, u: check_access(e2e_ctx, img_id, u),
            get_record_fn=lambda _id: {
                "cid": upload.cid,
                "original_hash": sha256_bytes(b"tampered-reference"),
            },
            ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=IPFS_URL),
        )

    # 9. Oracle negative matrix: tampered report, unauthorized, duplicate, pause, replacement
    in_payload = extract_dataset_input_features(
        FEATURES_CSV,
        dataset_image_id=783,
        forecast_date="2026-10-10",
        onchain_image_id=upload.image_id,
    )
    in_file, in_hash, rep_file, rep_hash, rep_obj = build_and_save_mock_artifacts(
        in_payload, oracle_dir, model_version=MOCK_MODEL_VERSION
    )
    pub = publish_mock_audit(
        ctx=e2e_ctx,
        oracle_address=oracle,
        input_file=in_file,
        input_hash=in_hash,
        report_file=rep_file,
        report_hash=rep_hash,
        report_payload=rep_obj,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(data, api_url=IPFS_URL, filename=rep_file.name),
    )

    # Tampered report detected
    fetched_bytes = ipfs_cat(pub.report_uri.removeprefix("ipfs://"), api_url=IPFS_URL)
    assert verify_sha256(fetched_bytes[:-2] + b"X\n", get_audit_record(e2e_ctx, pub.audit_id)["report_hash"]) is False

    raw_payload = {
        "imageId": upload.image_id,
        "modelVersion": encode_model_version(MOCK_MODEL_VERSION),
        "inputDataHash": in_hash,
        "reportHash": rep_hash,
        "periodStart": pub.period_start,
        "periodEnd": pub.period_end,
        "predictedRequestsScaled": pub.predicted_requests_scaled,
        "shouldCache": pub.should_cache,
        "reportURI": pub.report_uri,
    }
    with pytest.raises(BlockchainError) as dup_err:
        publish_audit_on_chain(e2e_ctx, oracle, raw_payload)
    assert dup_err.value.error_name == "DuplicateReport"

    with pytest.raises(BlockchainError) as unauth_err:
        publish_audit_on_chain(e2e_ctx, buyer, raw_payload)
    assert unauth_err.value.error_name == "AccessControlUnauthorizedAccount"

    set_contract_paused(e2e_ctx, e2e_ctx.cache_audit_registry, pauser, True)
    try:
        with pytest.raises(BlockchainError) as pause_err:
            publish_audit_on_chain(
                e2e_ctx, oracle, {**raw_payload, "reportHash": sha256_bytes(b"paused-report")}
            )
        assert pause_err.value.error_name == "EnforcedPause"
    finally:
        set_contract_paused(e2e_ctx, e2e_ctx.cache_audit_registry, pauser, False)

    replace_oracle_on_chain(e2e_ctx, admin, alt_oracle)
    try:
        with pytest.raises(BlockchainError) as replaced_err:
            publish_audit_on_chain(
                e2e_ctx, oracle, {**raw_payload, "reportHash": sha256_bytes(b"old-oracle-report")}
            )
        assert replaced_err.value.error_name == "AccessControlUnauthorizedAccount"
    finally:
        replace_oracle_on_chain(e2e_ctx, admin, oracle)

    # Clean up: withdraw and revoke
    withdraw_funds(e2e_ctx, owner, price_wei)
    revoke_access(e2e_ctx, owner, upload.image_id, buyer)
    assert check_access(e2e_ctx, upload.image_id, buyer) is False
