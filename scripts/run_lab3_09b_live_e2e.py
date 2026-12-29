"""Reproducible 14-step live HTTP end-to-end verification for LAB3-09B.

Starts isolated local IPFS Kubo 0.43.1, Hardhat Network (chainId=31337), deploys contracts,
launches real FastAPI/Uvicorn (--workers 1) against PostgreSQL 18, executes the full 14-step
non-custodial owner/buyer lifecycle using external Hardhat wallets, saves sanitized evidence
to runtime/api/lab3_09b_live_e2e_evidence.json (zero Bearer tokens or private keys), and
tears down spawned processes cleanly.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.blockchain_client import (
    buy_access,
    load_deployment,
    load_env_file,
    register_image_on_chain,
    revoke_access,
    set_sale,
)
from scripts.run_lab3_07_live_suite import _is_hardhat_up, _is_http_up, _npm_cmd, _wait_until
from scripts.run_lab3_09a_live_check import _configure_local_api_check, _local_hardhat_keys



def _kill_tree(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _make_demo_png() -> bytes:
    img = Image.new("RGB", (64, 48), color=(36, 132, 224))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _wallet_sign_in(client: httpx.Client, base_url: str, private_key: str) -> tuple[str, str, dict[str, Any]]:
    acct = Account.from_key(private_key)
    nonce_resp = client.get(f"{base_url}/api/auth/nonce", params={"address": acct.address})
    nonce_resp.raise_for_status()
    ndata = nonce_resp.json()

    signed = Account.sign_message(encode_defunct(text=ndata["message"]), private_key=private_key)
    sig_hex = "0x" + signed.signature.hex().removeprefix("0x")
    ver_resp = client.post(
        f"{base_url}/api/auth/verify",
        json={"address": acct.address, "signature": sig_hex, "nonce": ndata["nonce"]},
    )
    ver_resp.raise_for_status()
    vdata = ver_resp.json()
    return acct.address, str(vdata["access_token"]), vdata


def main() -> int:
    parser = argparse.ArgumentParser(description="Run LAB3-09B 14-step live HTTP E2E verification.")
    parser.add_argument("--port", type=int, default=8000, help="Local port for Uvicorn API server.")
    parser.add_argument(
        "--allow-existing-services",
        action="store_true",
        help="Reuse already-running local Hardhat (8545) / IPFS (5001) instead of failing.",
    )
    args = parser.parse_args()

    load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    load_env_file(REPO_ROOT / ".env")

    base_url = f"http://127.0.0.1:{args.port}"
    e2e_root = REPO_ROOT / "runtime" / "api" / f"lab3_09b_e2e_{secrets.token_hex(4)}"
    cold_dir = e2e_root / "cold"
    keys_dir = e2e_root / "keys"
    cold_dir.mkdir(parents=True, exist_ok=True)
    keys_dir.mkdir(parents=True, exist_ok=True)
    uvicorn_log_path = REPO_ROOT / "runtime" / "api" / "uvicorn_lab3_09b_e2e.log"
    uvicorn_log_path.parent.mkdir(parents=True, exist_ok=True)

    ipfs_up = _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True)
    hh_up = _is_hardhat_up("http://127.0.0.1:8545")
    if (ipfs_up or hh_up) and not args.allow_existing_services:
        raise RuntimeError(
            "Local IPFS (5001) or Hardhat (8545) is already running; pass --allow-existing-services to reuse."
        )

    env = os.environ.copy()
    manifest = e2e_root / "local-deployment.json"
    _configure_local_api_check(env, manifest)
    env["API_HOST"] = "127.0.0.1"
    env["API_PORT"] = str(args.port)
    env["API_WORKERS"] = "1"
    env["API_NETWORK"] = "localhost"
    env["COLD_STORAGE_DIR"] = str(cold_dir.resolve())
    env["FILE_KEYS_DIR"] = str(keys_dir.resolve())
    env["API_AUTH_SECRET"] = f"LiveE2E_Secret_{secrets.token_hex(24)}"

    ipfs_proc: subprocess.Popen[Any] | None = None
    hh_proc: subprocess.Popen[Any] | None = None
    api_proc: subprocess.Popen[Any] | None = None
    uvicorn_log_fh = None

    try:
        if not ipfs_up:
            kubo_bin = (REPO_ROOT / "runtime" / "tools" / "kubo" / ("ipfs.exe" if os.name == "nt" else "ipfs")).resolve()
            ipfs_proc = subprocess.Popen(
                [str(kubo_bin), "daemon"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _wait_until(lambda: _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True), "IPFS Kubo", 45)

        if not hh_up:
            hh_proc = subprocess.Popen(
                _npm_cmd(["--prefix", "contracts", "run", "node"]),
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _wait_until(lambda: _is_hardhat_up("http://127.0.0.1:8545"), "Hardhat Network", 45)

        _, _, _, oracle_key, owner_key, buyer_key = _local_hardhat_keys()
        env["ORACLE_PRIVATE_KEY"] = oracle_key

        print("=== deploy:local ===")
        subprocess.run(
            _npm_cmd(["--prefix", "contracts", "run", "deploy:local"]),
            cwd=str(REPO_ROOT),
            env=env,
            check=True,
        )

        # Unique deployment_id per E2E run so PostgreSQL rows & keys stay completely isolated!
        deployment_id = f"localhost-e2e09b-{secrets.token_hex(4)}"
        env["DEPLOYMENT_ID"] = deployment_id

        uvicorn_log_fh = open(uvicorn_log_path, "wb")
        api_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "backend.api.app:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
                "--workers",
                "1",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=uvicorn_log_fh,
            stderr=uvicorn_log_fh,
        )
        _wait_until(lambda: _is_http_up(f"{base_url}/openapi.json"), "FastAPI Uvicorn", 30)

        # External local wallet context (simulating MetaMask / ethers.js in browser — NEVER used by API server!)
        owner_addr_cs = Account.from_key(owner_key).address
        buyer_addr_cs = Account.from_key(buyer_key).address
        ext_ctx = load_deployment(
            manifest,
            REPO_ROOT,
            rpc_url="http://127.0.0.1:8545",
            load_env_signers=False,
            signer_keys={
                owner_addr_cs.lower(): owner_key,
                buyer_addr_cs.lower(): buyer_key,
            },
        )

        raw_png = _make_demo_png()
        raw_sha256 = "0x" + hashlib.sha256(raw_png).hexdigest()
        price_wei = 50_000_000_000_000_000  # 0.05 ETH

        with httpx.Client(timeout=20.0) as client:
            health = client.get(f"{base_url}/api/health").json()
            assert health["status"] == "healthy", health
            openapi = client.get(f"{base_url}/openapi.json").json()
            assert client.get(f"{base_url}/docs").status_code == 200

            # Step 1: Owner wallet authentication
            owner_addr, owner_token, owner_verify = _wallet_sign_in(client, base_url, owner_key)
            owner_headers = {"Authorization": f"Bearer {owner_token}"}

            # Step 2 & 3: Upload real PNG via POST /api/images/prepare
            prep_resp = client.post(
                f"{base_url}/api/images/prepare",
                headers=owner_headers,
                files={"file": ("lab3_e2e_demo.png", raw_png, "image/png")},
                data={"title": "Lab 3 Live E2E Image"},
            )
            assert prep_resp.status_code == 201, prep_resp.text
            prep_data = prep_resp.json()
            assert prep_data["original_hash"] == raw_sha256

            # Step 4: Register image on-chain using external local owner wallet
            onchain_image_id, register_tx_hash = register_image_on_chain(
                ext_ctx,
                owner=owner_addr,
                cid=prep_data["cid"],
                original_hash=bytes.fromhex(prep_data["original_hash"].removeprefix("0x")),
            )

            # Step 5: Confirm registration via POST /api/images/confirm
            conf_resp = client.post(
                f"{base_url}/api/images/confirm",
                headers=owner_headers,
                json={"upload_id": prep_data["upload_id"], "tx_hash": register_tx_hash},
            )
            assert conf_resp.status_code == 200, conf_resp.text
            conf_data = conf_resp.json()
            assert conf_data["image"]["image_id"] == str(onchain_image_id)

            # Step 6: Inspect catalog & image detail, then enable sale on-chain
            set_sale_tx = set_sale(ext_ctx, owner=owner_addr, image_id=onchain_image_id, price_wei=price_wei, enabled=True)
            cat_resp = client.get(f"{base_url}/api/images")
            assert cat_resp.status_code == 200 and cat_resp.json()["total_returned"] == 1
            det_pub = client.get(f"{base_url}/api/images/{onchain_image_id}").json()
            assert det_pub["status"] == "Active" and det_pub["sale"] == {"price_wei": str(price_wei), "enabled": True}

            # Step 7: Buyer wallet authentication
            buyer_addr, buyer_token, buyer_verify = _wallet_sign_in(client, base_url, buyer_key)
            buyer_headers = {"Authorization": f"Bearer {buyer_token}"}

            # Step 8: Buyer download DENIED before purchase (403)
            dl_before = client.get(f"{base_url}/api/images/{onchain_image_id}/content", headers=buyer_headers)
            assert dl_before.status_code == 403, dl_before.text

            # Step 9: Buyer purchases access via external local wallet tx
            deadline = int(time.time()) + 3600
            buy_tx = buy_access(ext_ctx, buyer=buyer_addr, image_id=onchain_image_id, price_wei=price_wei, deadline=deadline)

            # Step 10 & 11: Buyer downloads successfully via API, verify byte-for-byte SHA-256 + verify-integrity
            dl_1 = client.get(f"{base_url}/api/images/{onchain_image_id}/content", headers=buyer_headers)
            assert dl_1.status_code == 200, dl_1.text
            dl_1_sha = "0x" + hashlib.sha256(dl_1.content).hexdigest()
            assert dl_1.content == raw_png
            assert dl_1_sha == raw_sha256
            assert dl_1.headers["x-original-sha256"] == raw_sha256
            assert dl_1.headers["cache-control"] == "no-store"
            assert dl_1.headers["x-storage-source"] == "ipfs"

            vi_resp = client.post(f"{base_url}/api/images/{onchain_image_id}/verify-integrity", headers=buyer_headers)
            assert vi_resp.status_code == 200 and vi_resp.json()["verified"] is True

            # Step 12: Second download hits RAM cache (X-Storage-Source: ram_cache)
            dl_2 = client.get(f"{base_url}/api/images/{onchain_image_id}/content", headers=buyer_headers)
            assert dl_2.status_code == 200 and dl_2.content == raw_png
            assert dl_2.headers["x-storage-source"] == "ram_cache"

            # Step 13: Owner revokes buyer access on-chain
            revoke_tx = revoke_access(ext_ctx, owner=owner_addr, image_id=onchain_image_id, user=buyer_addr)

            # Step 14: Buyer download DENIED AGAIN even though image is resident in RAM cache!
            det_cached = client.get(f"{base_url}/api/images/{onchain_image_id}", headers=buyer_headers).json()
            assert det_cached["in_ram_cache"] is True and det_cached["has_access"] is False
            dl_after_revoke = client.get(f"{base_url}/api/images/{onchain_image_id}/content", headers=buyer_headers)
            assert dl_after_revoke.status_code == 403, dl_after_revoke.text

        evidence = {
            "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "api_base_url": base_url,
            "swagger_ui_url": f"{base_url}/docs",
            "openapi_paths": sorted(openapi["paths"].keys()),
            "deployment_id": deployment_id,
            "health_status": health["status"],
            "step_01_owner_auth": {
                "address": owner_addr,
                "roles": owner_verify["roles"],
                "bearer_token_redacted": "<REDACTED>",
            },
            "step_02_03_prepare": {
                "status_code": prep_resp.status_code,
                "upload_id": prep_data["upload_id"],
                "cid": prep_data["cid"],
                "original_hash": prep_data["original_hash"],
                "mime_type": prep_data["mime_type"],
                "size_bytes": prep_data["size_bytes"],
                "encrypted_size_bytes": prep_data["encrypted_size_bytes"],
            },
            "step_04_wallet_register_tx": {
                "image_id": onchain_image_id,
                "tx_hash": register_tx_hash,
            },
            "step_05_confirm": {
                "status_code": conf_resp.status_code,
                "status": conf_data["status"],
                "idempotent": conf_data["idempotent"],
                "image_id": conf_data["image"]["image_id"],
            },
            "step_06_catalog_and_sale": {
                "set_sale_tx_hash": set_sale_tx,
                "catalog_total_returned": cat_resp.json()["total_returned"],
                "status": det_pub["status"],
                "sale": det_pub["sale"],
                "in_ipfs": det_pub["in_ipfs"],
                "in_cold_storage": det_pub["in_cold_storage"],
            },
            "step_07_buyer_auth": {
                "address": buyer_addr,
                "roles": buyer_verify["roles"],
                "bearer_token_redacted": "<REDACTED>",
            },
            "step_08_download_denied_before_purchase": {
                "status_code": dl_before.status_code,
                "code": dl_before.json()["code"],
            },
            "step_09_buy_access_tx": {
                "tx_hash": buy_tx,
                "price_wei": str(price_wei),
            },
            "step_10_11_download_and_sha256": {
                "status_code": dl_1.status_code,
                "x_storage_source": dl_1.headers["x-storage-source"],
                "cache_control": dl_1.headers["cache-control"],
                "x_original_sha256": dl_1.headers["x-original-sha256"],
                "sha256_exact_match": dl_1_sha == raw_sha256,
                "verify_integrity_verified": vi_resp.json()["verified"],
            },
            "step_12_second_download_cache_hit": {
                "status_code": dl_2.status_code,
                "x_storage_source": dl_2.headers["x-storage-source"],
                "bytes_match": dl_2.content == raw_png,
            },
            "step_13_revoke_access_tx": {
                "tx_hash": revoke_tx,
            },
            "step_14_download_denied_after_revoke_with_cache_resident": {
                "in_ram_cache": det_cached["in_ram_cache"],
                "has_access": det_cached["has_access"],
                "status_code": dl_after_revoke.status_code,
                "code": dl_after_revoke.json()["code"],
            },
        }

        out_path = REPO_ROOT / "runtime" / "api" / "lab3_09b_live_e2e_evidence.json"
        out_path.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        print("\n=== LAB3-09B Live 14-Step HTTP E2E Verification ===")
        print(json.dumps(evidence, indent=2))
        print(f"Saved sanitized evidence to {out_path}")
        return 0
    finally:
        _kill_tree(api_proc)
        if uvicorn_log_fh is not None:
            try:
                uvicorn_log_fh.close()
            except Exception:
                pass
        _kill_tree(hh_proc)
        _kill_tree(ipfs_proc)
        shutil.rmtree(e2e_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
