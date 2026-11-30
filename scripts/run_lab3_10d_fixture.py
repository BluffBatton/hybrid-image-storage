"""Prepare the isolated LAB3-10D browser fixture and drive a scoped indexer rescan."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
from pathlib import Path

import httpx
import uvicorn
from eth_account import Account
from PIL import Image

from backend.blockchain_client import load_deployment, register_image_on_chain, set_sale
from backend.db import assert_test_database_url, get_connection
from scripts.run_lab3_07_live_suite import _load_env_if_present
from scripts.run_lab3_09a_live_check import _local_hardhat_keys
from scripts.run_lab3_09b_live_e2e import _wallet_sign_in


ROOT = Path(__file__).resolve().parents[1]
STAND = ROOT / "runtime" / "frontend" / "lab3-10d"
RPC = "http://127.0.0.1:8556"
API = "http://127.0.0.1:8113"


def serve(port: int, deployment: str, manifest: Path, database: str, auth_secret: str) -> None:
    os.environ.update(
        DATABASE_URL=database,
        API_AUTH_SECRET=auth_secret,
        API_NETWORK="localhost",
        EXPECTED_CHAIN_ID="31337",
        ETHEREUM_RPC_URL=RPC,
        IPFS_API_URL="http://127.0.0.1:5012/api/v0",
        DEPLOYMENT_ID=deployment,
        DEPLOYMENT_MANIFEST_PATH=str(manifest),
        COLD_STORAGE_DIR=str(STAND / "cold"),
        FILE_KEYS_DIR=str(STAND / "keys"),
        ORACLE_ARTIFACTS_DIR=str(STAND / "oracle"),
        ORACLE_PRIVATE_KEY=_local_hardhat_keys()[3],
        ML_ARTIFACTS_DIR=str(ROOT / "ml" / "artifacts" if port == 8113 else STAND / "unavailable-model"),
        API_WORKERS="1",
        API_CORS_ORIGINS=f"http://127.0.0.1:{port - 2930}",
    )
    (STAND / ("api.pid" if port == 8113 else "degraded-api.pid")).write_text(str(os.getpid()), encoding="ascii")
    uvicorn.run("backend.api.app:create_app", factory=True, host="127.0.0.1", port=port, workers=1, access_log=False)


def seed(deployment: str, manifest: Path, database: str) -> None:
    owner_key = _local_hardhat_keys()[4]
    owner = Account.from_key(owner_key).address
    chain = load_deployment(manifest, ROOT, rpc_url=RPC, load_env_signers=False, signer_keys={owner.lower(): owner_key})
    with httpx.Client(base_url=API, timeout=20) as client:
        health = client.get("/api/health").json()
        if health["deployment_id"] != deployment or chain.chain_id != 31337 or chain.image_registry.functions.totalImages().call():
            raise RuntimeError("Seeding requires the empty isolated LAB3-10D deployment.")
        _, token, _ = _wallet_sign_in(client, API, owner_key)
        headers = {"Authorization": f"Bearer {token}"}
        for title, color in [("Demo Ocean", (36, 132, 224)), ("Demo Sunset", (242, 102, 70))]:
            stream = io.BytesIO()
            Image.new("RGB", (64, 48), color=color).save(stream, format="PNG")
            content = stream.getvalue()
            response = client.post("/api/images/prepare", headers=headers, data={"title": title},
                                   files={"file": (title.lower().replace(" ", "-") + ".png", content, "image/png")})
            response.raise_for_status()
            prepared = response.json()
            digest = hashlib.sha256(content)
            assert prepared["original_hash"] == "0x" + digest.hexdigest()
            image_id, tx = register_image_on_chain(chain, owner=owner, cid=prepared["cid"], original_hash=digest.digest())
            client.post("/api/images/confirm", headers=headers,
                        json={"upload_id": prepared["upload_id"], "tx_hash": tx}).raise_for_status()
            set_sale(chain, owner=owner, image_id=image_id, price_wei=50_000_000_000_000_000, enabled=True)

    with get_connection(database) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE images SET dataset_image_id = 783 WHERE chain_id = 31337 AND deployment_id = %s "
            "AND registry_address = %s AND image_id = 1 RETURNING image_id",
            (deployment, chain.image_registry.address.lower()),
        )
        assert cur.fetchone(), "Missing synthetic demonstration fixture"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve", "seed", "rescan", "checkpoint"])
    parser.add_argument("--port", type=int, choices=[8113, 8114], default=8113)
    args = parser.parse_args()
    deployment = os.environ.get("LAB3_10D_DEPLOYMENT", "localhost-frontend-lab3-10d")
    if not re.fullmatch(r"localhost-frontend-lab3-10d(?:-[a-z0-9]+)?", deployment):
        parser.error("Select an isolated LAB3-10D deployment ID")
    manifest = STAND / "local-deployment.json"
    if json.loads(manifest.read_text(encoding="utf-8"))["chainId"] != 31337:
        parser.error("The fixture requires a local Hardhat deployment manifest")
    config: dict[str, str] = {}
    _load_env_if_present(ROOT / ".env", config)
    database = config["TEST_DATABASE_URL"]
    assert_test_database_url(database)
    if args.action == "serve":
        serve(args.port, deployment, manifest, database, config["API_AUTH_SECRET"])
    elif args.action == "seed":
        seed(deployment, manifest, database)
    else:
        with get_connection(database) as conn, conn.cursor() as cur:
            if args.action == "rescan":
                cur.execute("DELETE FROM chain_sync_state WHERE chain_id = 31337 AND deployment_id = %s", (deployment,))
                assert cur.rowcount == 3, "The isolated indexer must have three saved checkpoints"
            else:
                cur.execute("SELECT last_synced_block FROM chain_sync_state WHERE chain_id = 31337 AND deployment_id = %s", (deployment,))
                print(len(cur.fetchall()))


if __name__ == "__main__":
    main()
