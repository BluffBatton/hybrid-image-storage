"""Reproducible seed script for Lab 2 (localhost and Sepolia).

Registers synthetic encrypted PNG images in IPFS Kubo + cold backup + ImageRegistry,
enables demo sale terms in AccessPayment, and writes a public-only seed manifest
(no AES keys, no private keys, no secret RPC URLs).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.blockchain_client import (
    DeploymentContext,
    explorer_address_url,
    explorer_tx_url,
    get_image_record,
    get_manifest_path,
    get_tx_gas_used,
    load_deployment,
    load_env_file,
    register_image_on_chain,
    set_sale,
)
from backend.crypto_storage import create_synthetic_png
from backend.image_flow import upload_and_register_image
from backend.ipfs_client import DEFAULT_IPFS_API_URL, ipfs_add_and_pin, ipfs_version

LOCAL_DEMO_PRICES_WEI = (
    50_000_000_000_000_000,   # 0.05 ETH
    100_000_000_000_000_000,  # 0.10 ETH
)
SEPOLIA_DEMO_PRICES_WEI = (
    500_000_000_000_000,      # 0.0005 ETH
    1_000_000_000_000_000,    # 0.0010 ETH
)


def get_seed_manifest_path(repo_root: Path, network_name: str) -> Path:
    """Return the path to the public seed manifest for the selected network."""
    return repo_root / "runtime" / f"seed-{network_name.strip().lower()}.json"


def check_seed_guard(
    seed_path: Path,
    registry_address: str,
    chain_id: int,
    force: bool = False,
) -> None:
    """Prevent accidental duplicate paid seed runs against the same deployment."""
    if force or not seed_path.is_file():
        return
    try:
        existing = json.loads(seed_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    same_chain = int(existing.get("chainId", -1)) == chain_id
    same_registry = (
        str(existing.get("contracts", {}).get("ImageRegistry", "")).lower()
        == registry_address.lower()
    )
    if same_chain and same_registry and existing.get("images"):
        raise RuntimeError(
            f"Seed data already exists for ImageRegistry {registry_address} "
            f"(chainId={chain_id}) in {seed_path}. Re-run with --force to register additional images."
        )


def demo_price_wei(network_name: str, index: int) -> int:
    prices = SEPOLIA_DEMO_PRICES_WEI if network_name == "sepolia" else LOCAL_DEMO_PRICES_WEI
    return prices[index % len(prices)]


def make_demo_png(color: tuple[int, int, int]) -> bytes:
    """Build a 64x48 fixture for the Lab 3 API and browser scenarios."""
    from PIL import Image  # Pillow is optional for the Lab 2 CLI.

    stream = io.BytesIO()
    Image.new("RGB", (64, 48), color=color).save(stream, format="PNG")
    return stream.getvalue()


def format_eth(wei: int) -> str:
    return f"{Decimal(wei) / Decimal(10**18):.6f}".rstrip("0").rstrip(".")


def connect_demo(repo_root: Path, network_name: str) -> tuple[DeploymentContext, str, str]:
    """Check the selected deployment and IPFS before running either demo CLI."""
    load_env_file(repo_root / ".env")
    manifest_path = get_manifest_path(repo_root, network_name)
    rpc_override = os.getenv("ETHEREUM_RPC_URL") if network_name == "localhost" else None
    ctx = load_deployment(manifest_path, repo_root, rpc_url=rpc_override)

    ipfs_url = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
    kubo_ver = ipfs_version(ipfs_url)
    return ctx, ipfs_url, kubo_ver


def seed_demo_data(
    network_name: str = "localhost",
    count: int = 2,
    force: bool = False,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Upload synthetic demo images, register them on-chain, set sale terms, and save manifest."""
    if count < 1 or count > 5:
        raise ValueError("count must be between 1 and 5")

    ctx, ipfs_url, kubo_ver = connect_demo(repo_root, network_name)

    seed_path = get_seed_manifest_path(repo_root, ctx.network_name)
    check_seed_guard(
        seed_path=seed_path,
        registry_address=ctx.image_registry.address,
        chain_id=ctx.chain_id,
        force=force,
    )

    cold_dir = Path(os.getenv("COLD_STORAGE_DIR", str(repo_root / "runtime" / "cold")))
    keys_dir = Path(os.getenv("FILE_KEYS_DIR", str(repo_root / "runtime" / "keys")))
    owner = ctx.accounts["owner"]

    seeded_images: list[dict[str, Any]] = []
    for idx in range(count):
        variant = idx + 1
        png_bytes = create_synthetic_png(variant=variant)
        upload = upload_and_register_image(
            original_bytes=png_bytes,
            owner_address=owner,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            ipfs_add_fn=lambda data, v=variant: ipfs_add_and_pin(
                data, api_url=ipfs_url, filename=f"seed_image_{v}.enc"
            ),
            register_fn=lambda addr, cid, h: register_image_on_chain(ctx, addr, cid, h),
            get_record_fn=lambda img_id: get_image_record(ctx, img_id),
        )
        price = demo_price_wei(ctx.network_name, idx)
        sale_tx_hash = set_sale(ctx, owner, upload.image_id, price, True)

        reg_gas = get_tx_gas_used(ctx, upload.tx_hash)
        sale_gas = get_tx_gas_used(ctx, sale_tx_hash)

        seeded_images.append(
            {
                "imageId": upload.image_id,
                "variant": variant,
                "owner": owner,
                "cid": upload.cid,
                "originalHash": upload.original_hash_hex,
                "encryptedSizeBytes": upload.encrypted_size_bytes,
                "priceWei": price,
                "saleEnabled": True,
                "registerTxHash": upload.tx_hash,
                "registerGasUsed": reg_gas,
                "setSaleTxHash": sale_tx_hash,
                "setSaleGasUsed": sale_gas,
            }
        )

    seed_manifest: dict[str, Any] = {
        "network": ctx.network_name,
        "chainId": ctx.chain_id,
        "seededAt": datetime.now(timezone.utc).isoformat(),
        "ipfsVersion": kubo_ver,
        "contracts": {
            "ImageRegistry": ctx.image_registry.address,
            "AccessPayment": ctx.access_payment.address,
            "CacheAuditRegistry": ctx.cache_audit_registry.address,
        },
        "images": seeded_images,
    }
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    seed_path.write_text(json.dumps(seed_manifest, indent=2) + "\n", encoding="utf-8")

    print("=== Hybrid Image Storage — Seed Demo Data ===")
    print(f"Network            : {ctx.network_name} (chainId={ctx.chain_id})")
    print(f"IPFS Kubo version  : {kubo_ver} ({ipfs_url})")
    print(f"ImageRegistry      : {ctx.image_registry.address}")
    if url := explorer_address_url(ctx, ctx.image_registry.address):
        print(f"  Explorer         : {url}")
    print(f"AccessPayment      : {ctx.access_payment.address}")
    print(f"Owner account      : {owner}")
    for item in seeded_images:
        print(f"\n[Image #{item['imageId']}]")
        print(f"  CID              : {item['cid']}")
        print(f"  SHA-256 original : {item['originalHash']}")
        print(f"  Sale price       : {item['priceWei']} wei ({format_eth(item['priceWei'])} ETH)")
        print(f"  registerImage tx : {item['registerTxHash']} (gas={item['registerGasUsed']})")
        if url := explorer_tx_url(ctx, item["registerTxHash"]):
            print(f"    Explorer       : {url}")
        print(f"  setSale tx       : {item['setSaleTxHash']} (gas={item['setSaleGasUsed']})")
        if url := explorer_tx_url(ctx, item["setSaleTxHash"]):
            print(f"    Explorer       : {url}")
    print(f"\nSaved public seed manifest: {seed_path}")
    return seed_manifest


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Seed synthetic encrypted demo images and sale terms (Lab 2)."
    )
    parser.add_argument(
        "--network",
        choices=("localhost", "sepolia"),
        default="localhost",
        help="Target Ethereum network (default: localhost).",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=2,
        help="Number of synthetic images to seed (1..5, default: 2).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow seeding additional images into an already seeded deployment.",
    )
    args = parser.parse_args()
    seed_demo_data(network_name=args.network, count=args.count, force=args.force)


if __name__ == "__main__":
    main()
