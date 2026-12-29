"""Unified end-to-end Lab 2 demonstration script (localhost and Sepolia).

Reuses backend/ and oracle/ components to execute the complete 17-step defense
scenario (plus an optional emergency pause / replaceOracle / unpause incident demo)
without exposing private keys, AES keys, or secret RPC URLs.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.blockchain_client import (
    DeploymentContext,
    buy_access,
    check_access,
    explorer_address_url,
    explorer_tx_url,
    get_active_oracle,
    get_image_record,
    get_manifest_path,
    get_payment_balance,
    get_sale_terms,
    get_tx_gas_used,
    has_oracle_role,
    load_deployment,
    load_env_file,
    replace_oracle_on_chain,
    revoke_access,
    set_contract_paused,
    withdraw_funds,
)
from backend.crypto_storage import sha256_hex, verify_sha256
from backend.image_flow import AccessDeniedError, retrieve_and_verify_image
from backend.ipfs_client import DEFAULT_IPFS_API_URL, ipfs_add_and_pin, ipfs_cat, ipfs_version
from oracle.mock_oracle import (
    DEFAULT_DATASET_IMAGE_ID,
    DEFAULT_FORECAST_DATE,
    MOCK_MODEL_VERSION,
    PREDICTION_SCALE,
    build_and_save_mock_artifacts,
    decode_model_version,
    extract_dataset_input_features,
    publish_mock_audit,
    verify_published_report,
)
from scripts.seed_demo import get_seed_manifest_path

IMAGE_STATUS_ACTIVE = 1  # ImageRegistry.ImageStatus { Unregistered=0, Active=1, Suspended=2 }


def _format_eth(wei: int) -> str:
    return f"{Decimal(wei) / Decimal(10**18):.6f}".rstrip("0").rstrip(".")


def _print_tx(ctx: DeploymentContext, label: str, tx_hash: str) -> int:
    gas_used = get_tx_gas_used(ctx, tx_hash)
    print(f"  {label:<18}: {tx_hash} (gas={gas_used})")
    if url := explorer_tx_url(ctx, tx_hash):
        print(f"    Explorer        : {url}")
    return gas_used


def _load_seeded_image(
    ctx: DeploymentContext,
    repo_root: Path,
    requested_image_id: int | None,
) -> dict[str, Any]:
    seed_path = get_seed_manifest_path(repo_root, ctx.network_name)
    if not seed_path.is_file():
        raise RuntimeError(
            f"Seed manifest not found at {seed_path}. "
            f"Run: python scripts/seed_demo.py --network {ctx.network_name}"
        )
    seed_data = json.loads(seed_path.read_text(encoding="utf-8"))
    if int(seed_data.get("chainId", -1)) != ctx.chain_id:
        raise RuntimeError("Seed manifest chainId does not match connected network")
    if (
        str(seed_data.get("contracts", {}).get("ImageRegistry", "")).lower()
        != ctx.image_registry.address.lower()
    ):
        raise RuntimeError(
            "Seed manifest belongs to a different ImageRegistry deployment. "
            f"Re-run: python scripts/seed_demo.py --network {ctx.network_name}"
        )
    images = seed_data.get("images", [])
    if not images:
        raise RuntimeError(f"Seed manifest {seed_path} contains no images")
    if requested_image_id is None:
        return images[0]
    for item in images:
        if int(item["imageId"]) == requested_image_id:
            return item
    raise RuntimeError(f"imageId={requested_image_id} not found in {seed_path}")


def _run_incident_demo(ctx: DeploymentContext) -> None:
    admin = ctx.accounts["admin"]
    pauser = ctx.accounts["pauser"]
    original_oracle = get_active_oracle(ctx)
    # Pick an alternate non-zero address that differs from the current active oracle.
    candidates = [ctx.accounts["buyer"], ctx.accounts["owner"], ctx.accounts["deployer"]]
    backup_oracle = next(addr for addr in candidates if addr.lower() != original_oracle.lower())

    print("\n[Optional Incident Demo] Emergency pause -> replaceOracle -> unpause -> restore")
    pause_tx = set_contract_paused(ctx, ctx.cache_audit_registry, pauser, True)
    _print_tx(ctx, "pause()", pause_tx)
    if not bool(ctx.cache_audit_registry.functions.paused().call()):
        raise RuntimeError("Expected CacheAuditRegistry.paused() == True")

    replace_tx = replace_oracle_on_chain(ctx, admin, backup_oracle)
    _print_tx(ctx, "replaceOracle()", replace_tx)
    if (
        get_active_oracle(ctx).lower() != backup_oracle.lower()
        or has_oracle_role(ctx, original_oracle)
        or not has_oracle_role(ctx, backup_oracle)
    ):
        raise RuntimeError("replaceOracle verification failed")
    print(f"  Active oracle now : {backup_oracle} (old oracle revoked)")

    unpause_tx = set_contract_paused(ctx, ctx.cache_audit_registry, pauser, False)
    _print_tx(ctx, "unpause()", unpause_tx)
    if bool(ctx.cache_audit_registry.functions.paused().call()):
        raise RuntimeError("Expected CacheAuditRegistry.paused() == False")

    restore_tx = replace_oracle_on_chain(ctx, admin, original_oracle)
    _print_tx(ctx, "restoreOracle()", restore_tx)
    if get_active_oracle(ctx).lower() != original_oracle.lower():
        raise RuntimeError("Failed to restore original active oracle")
    print(f"  Restored oracle   : {original_oracle}")


def run_full_demo(
    network_name: str = "localhost",
    image_id: int | None = None,
    dataset_date: str = DEFAULT_FORECAST_DATE,
    include_incident_demo: bool = False,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Execute all 17 steps of the Lab 2 main scenario and return structured summary."""
    load_env_file(repo_root / ".env")
    manifest_path = get_manifest_path(repo_root, network_name)
    rpc_override = os.getenv("ETHEREUM_RPC_URL") if network_name == "localhost" else None
    ctx = load_deployment(manifest_path, repo_root, rpc_url=rpc_override)

    ipfs_url = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
    kubo_ver = ipfs_version(ipfs_url)
    cold_dir = Path(os.getenv("COLD_STORAGE_DIR", str(repo_root / "runtime" / "cold")))
    keys_dir = Path(os.getenv("FILE_KEYS_DIR", str(repo_root / "runtime" / "keys")))
    oracle_dir = repo_root / "runtime" / "oracle"
    features_csv = repo_root / "data" / "processed" / "daily_features.csv"

    owner = ctx.accounts["owner"]
    buyer = ctx.accounts["buyer"]
    oracle = ctx.accounts["oracle"]

    # Step 1: Network, contracts, and IPFS connectivity
    print("============================================================")
    print(" Hybrid Image Storage — Lab 2 End-to-End Demonstration")
    print("============================================================")
    print(f"[Step 1] Environment & connectivity verified")
    print(f"  Network           : {ctx.network_name} (chainId={ctx.chain_id})")
    print(f"  IPFS Kubo         : {kubo_ver} ({ipfs_url})")
    for label, addr in (
        ("ImageRegistry", ctx.image_registry.address),
        ("AccessPayment", ctx.access_payment.address),
        ("CacheAuditRegistry", ctx.cache_audit_registry.address),
    ):
        print(f"  {label:<18}: {addr}")
        if url := explorer_address_url(ctx, addr):
            print(f"    Explorer        : {url}")

    # Step 2: Load seeded image and verify on-chain ImageRecord
    seeded = _load_seeded_image(ctx, repo_root, image_id)
    target_image_id = int(seeded["imageId"])
    rec = get_image_record(ctx, target_image_id)
    if (
        rec["cid"] != seeded["cid"]
        or ("0x" + rec["original_hash"].hex()) != seeded["originalHash"]
        or rec["owner"].lower() != owner.lower()
        or rec["status"] != IMAGE_STATUS_ACTIVE
    ):
        raise RuntimeError(f"On-chain ImageRecord #{target_image_id} mismatches seed manifest")
    print(f"\n[Step 2] Loaded seeded imageId={target_image_id}")
    print(f"  Owner             : {rec['owner']} (status=Active)")
    print(f"  CID               : {rec['cid']}")
    print(f"  SHA-256 original  : 0x{rec['original_hash'].hex()}")

    # Step 3: Verify buyer has no access before purchase (fail-closed)
    has_before = check_access(ctx, target_image_id, buyer)
    if has_before:
        raise RuntimeError(
            f"Buyer {buyer} already has access to imageId={target_image_id}; "
            "seed a fresh image or revoke access first."
        )
    denied_before = False
    try:
        retrieve_and_verify_image(
            image_id=target_image_id,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img, usr: check_access(ctx, img, usr),
            get_record_fn=lambda img: get_image_record(ctx, img),
            ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=ipfs_url),
        )
    except AccessDeniedError:
        denied_before = True
    if not denied_before:
        raise RuntimeError("Expected AccessDeniedError before purchase")
    print(f"\n[Step 3] Buyer access before purchase: hasAccess=False -> retrieval DENIED (fail-closed)")

    # Step 4: Read sale price from AccessPayment
    price_wei, sale_enabled = get_sale_terms(ctx, target_image_id)
    if not sale_enabled or price_wei <= 0:
        raise RuntimeError(f"Sale is not enabled for imageId={target_image_id}")
    print(f"\n[Step 4] On-chain sale terms: enabled={sale_enabled}, price={price_wei} wei ({_format_eth(price_wei)} ETH)")

    # Step 5: Buyer purchases access via buyAccess
    latest_ts = int(ctx.w3.eth.get_block("latest")["timestamp"])
    deadline = latest_ts + 3600
    buy_tx = buy_access(ctx, buyer, target_image_id, price_wei, deadline)
    if not check_access(ctx, target_image_id, buyer):
        raise RuntimeError("Expected hasAccess == True after buyAccess")
    print(f"\n[Step 5] Buyer purchased access (hasAccess=True)")
    _print_tx(ctx, "buyAccess()", buy_tx)

    # Steps 6-8: Fetch encrypted object from IPFS, decrypt AES-256-GCM, verify original SHA-256
    retrieved = retrieve_and_verify_image(
        image_id=target_image_id,
        user_address=buyer,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img, usr: check_access(ctx, img, usr),
        get_record_fn=lambda img: get_image_record(ctx, img),
        ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=ipfs_url),
    )
    if retrieved.source != "ipfs":
        raise RuntimeError(f"Expected retrieval from IPFS, got {retrieved.source}")
    print(f"\n[Steps 6-8] Authorized retrieval, AES-256-GCM decryption & original SHA-256 check")
    print(f"  Source            : {retrieved.source} (CID={retrieved.cid})")
    print(f"  Plaintext bytes   : {len(retrieved.plaintext)}")
    print(f"  Original SHA-256  : PASS (MATCH: {retrieved.computed_hash_hex})")

    # Step 9: Tampered copy SHA-256 check (original remains untouched)
    tampered_copy = bytearray(retrieved.plaintext)
    tampered_copy[0] ^= 0x01
    tampered_bytes = bytes(tampered_copy)
    if verify_sha256(tampered_bytes, rec["original_hash"]):
        raise RuntimeError("Tampered image unexpectedly matched originalHash")
    print(f"\n[Step 9] Tampered image copy SHA-256 check: FAIL (MISMATCH: {sha256_hex(tampered_bytes)})")

    # Steps 10-12: Mock Oracle forecast, canonical JSON artifacts, IPFS report pin, publishAudit
    input_payload = extract_dataset_input_features(
        features_csv_path=features_csv,
        dataset_image_id=DEFAULT_DATASET_IMAGE_ID,
        forecast_date=dataset_date,
        onchain_image_id=target_image_id,
    )
    input_file, input_hash, report_file, report_hash, report_payload = build_and_save_mock_artifacts(
        input_payload=input_payload,
        output_dir=oracle_dir,
        model_version=MOCK_MODEL_VERSION,
    )
    pub = publish_mock_audit(
        ctx=ctx,
        oracle_address=oracle,
        input_file=input_file,
        input_hash=input_hash,
        report_file=report_file,
        report_hash=report_hash,
        report_payload=report_payload,
        ipfs_add_fn=lambda data: ipfs_add_and_pin(
            data, api_url=ipfs_url, filename=report_file.name
        ),
    )
    predicted_display = Decimal(pub.predicted_requests_scaled) / Decimal(PREDICTION_SCALE)
    print(f"\n[Steps 10-12] Mock Oracle forecast published to IPFS & CacheAuditRegistry")
    print(f"  auditId           : {pub.audit_id}")
    print(f"  modelVersion      : {pub.model_version} (mode=mock, date={dataset_date}, dataset_image_id={pub.dataset_image_id})")
    print(f"  Forecast          : {predicted_display:.2f} (scaled={pub.predicted_requests_scaled}, shouldCache={pub.should_cache})")
    print(f"  inputDataHash     : {pub.input_data_hash_hex}")
    print(f"  reportHash        : {pub.report_hash_hex}")
    print(f"  reportURI         : {pub.report_uri}")
    _print_tx(ctx, "publishAudit()", pub.tx_hash)

    # Steps 13-14: Verify all 11 AuditRecord fields, IPFS report hash, input hash, and tampered report
    report_ok, fetched_report, audit_rec = verify_published_report(
        ctx=ctx,
        audit_id=pub.audit_id,
        ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=ipfs_url),
        input_file=pub.input_file,
    )
    if not report_ok:
        raise RuntimeError("Published report hash verification failed")
    tampered_report = bytearray(fetched_report)
    tampered_report[-2] ^= 0x01
    if verify_sha256(bytes(tampered_report), audit_rec["report_hash"]):
        raise RuntimeError("Tampered report unexpectedly matched reportHash")
    print(f"\n[Steps 13-14] AuditRecord (11 fields) & IPFS report integrity verified")
    print(
        f"  AuditRecord       : imageId={audit_rec['image_id']}, "
        f"modelVersion={decode_model_version(audit_rec['model_version'])}, "
        f"oracle={audit_rec['oracle']}, publishedAt={audit_rec['published_at']}"
    )
    print(f"  Input SHA-256     : PASS (MATCH)")
    print(f"  Report SHA-256    : PASS (MATCH: {sha256_hex(fetched_report)})")
    print(f"  Tampered report   : FAIL (MISMATCH: {sha256_hex(bytes(tampered_report))})")

    # Step 15: Owner withdraws accumulated payment via withdraw
    bal_before = get_payment_balance(ctx, owner)
    if bal_before < price_wei:
        raise RuntimeError(f"Insufficient owner balance: {bal_before} < {price_wei}")
    withdraw_tx = withdraw_funds(ctx, owner, price_wei)
    bal_after = get_payment_balance(ctx, owner)
    if bal_after != bal_before - price_wei:
        raise RuntimeError("Owner withdrawable balance mismatch after withdraw")
    print(f"\n[Step 15] Owner withdrew {price_wei} wei ({_format_eth(price_wei)} ETH); remaining balance={bal_after} wei")
    _print_tx(ctx, "withdraw()", withdraw_tx)

    # Step 16: Owner revokes buyer access
    revoke_tx = revoke_access(ctx, owner, target_image_id, buyer)
    if check_access(ctx, target_image_id, buyer):
        raise RuntimeError("Expected hasAccess == False after revokeAccess")
    print(f"\n[Step 16] Owner revoked buyer access (hasAccess=False)")
    _print_tx(ctx, "revokeAccess()", revoke_tx)

    # Step 17: Repeated retrieval attempt by buyer is denied
    denied_after = False
    try:
        retrieve_and_verify_image(
            image_id=target_image_id,
            user_address=buyer,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img, usr: check_access(ctx, img, usr),
            get_record_fn=lambda img: get_image_record(ctx, img),
            ipfs_cat_fn=lambda cid: ipfs_cat(cid, api_url=ipfs_url),
        )
    except AccessDeniedError:
        denied_after = True
    if not denied_after:
        raise RuntimeError("Expected AccessDeniedError after revokeAccess")
    print(f"\n[Step 17] Repeated buyer retrieval after revoke: DENIED (fail-closed)")

    if include_incident_demo:
        _run_incident_demo(ctx)

    print("\n============================================================")
    print(" DEMO RESULT: ALL 17 STEPS PASSED")
    print("============================================================")

    return {
        "network": ctx.network_name,
        "chainId": ctx.chain_id,
        "imageId": target_image_id,
        "cid": rec["cid"],
        "auditId": pub.audit_id,
        "transactions": {
            "buyAccess": buy_tx,
            "publishAudit": pub.tx_hash,
            "withdraw": withdraw_tx,
            "revokeAccess": revoke_tx,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the unified 17-step Lab 2 end-to-end demonstration."
    )
    parser.add_argument(
        "--network",
        choices=("localhost", "sepolia"),
        default="localhost",
        help="Target Ethereum network (default: localhost).",
    )
    parser.add_argument(
        "--image-id",
        type=int,
        default=None,
        help="Optional seeded imageId to use (defaults to first image in seed manifest).",
    )
    parser.add_argument(
        "--dataset-date",
        default=DEFAULT_FORECAST_DATE,
        help=f"Historical Lab 1 dataset date YYYY-MM-DD (default: {DEFAULT_FORECAST_DATE}).",
    )
    parser.add_argument(
        "--include-incident-demo",
        action="store_true",
        help="Also demonstrate pause -> replaceOracle -> unpause -> restore on CacheAuditRegistry.",
    )
    args = parser.parse_args()
    run_full_demo(
        network_name=args.network,
        image_id=args.image_id,
        dataset_date=args.dataset_date,
        include_incident_demo=args.include_incident_demo,
    )


if __name__ == "__main__":
    main()
