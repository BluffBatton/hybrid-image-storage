"""Prepare isolated frontend browser fixtures and drive a scoped indexer rescan."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path

import httpx
import uvicorn
from eth_account import Account
from psycopg.conninfo import make_conninfo

from backend.blockchain_client import load_deployment, register_image_on_chain, set_sale
from backend.db import assert_test_database_url, get_connection
from scripts.run_lab3_07_live_suite import _load_env_if_present
from scripts.run_lab3_09a_live_check import _local_hardhat_keys
from scripts.run_lab3_09b_live_e2e import _wallet_sign_in
from scripts.seed_demo import make_demo_png


ROOT = Path(__file__).resolve().parents[1]
STAND = ROOT / "runtime" / "frontend" / "lab3-10d"
RPC_PORT = 8556


def serve(port: int, deployment: str, manifest: Path, database: str, auth_secret: str) -> None:
    stand = manifest.parent
    acceptance = port >= 8115
    rpc_port = 8557 if acceptance else RPC_PORT
    degraded = port in (8112, 8114)
    os.environ.update(
        DATABASE_URL=make_conninfo(database, port=1, connect_timeout=1) if port == 8116 else database,
        API_AUTH_SECRET=auth_secret,
        API_NETWORK="localhost",
        EXPECTED_CHAIN_ID="31337",
        ETHEREUM_RPC_URL=f"http://127.0.0.1:{rpc_port}",
        IPFS_API_URL=f"http://127.0.0.1:{1 if port == 8117 else 5013 if acceptance else 5012}/api/v0",
        DEPLOYMENT_ID=deployment,
        DEPLOYMENT_MANIFEST_PATH=str(manifest),
        COLD_STORAGE_DIR=str(stand / "cold"),
        FILE_KEYS_DIR=str(stand / "keys"),
        ORACLE_ARTIFACTS_DIR=str(stand / "oracle"),
        ORACLE_PRIVATE_KEY=_local_hardhat_keys(rpc_port)[3],
        ML_ARTIFACTS_DIR=str(stand / "unavailable-model" if degraded else ROOT / "ml" / "artifacts"),
        API_WORKERS="1",
        API_CORS_ORIGINS=f"http://127.0.0.1:{port - 2930}",
    )
    pid_file = {8116: "database-unavailable.pid", 8117: "ipfs-unavailable.pid"}.get(port, "degraded-api.pid" if degraded else "api.pid")
    (stand / pid_file).write_text(str(os.getpid()), encoding="ascii")
    uvicorn.run("backend.api.app:create_app", factory=True, host="127.0.0.1", port=port, workers=1, access_log=False)


def seed(port: int, deployment: str, manifest: Path, database: str) -> None:
    owner_key = _local_hardhat_keys(RPC_PORT)[4]
    owner = Account.from_key(owner_key).address
    chain = load_deployment(manifest, ROOT, rpc_url=f"http://127.0.0.1:{RPC_PORT}", load_env_signers=False, signer_keys={owner.lower(): owner_key})
    api_url = f"http://127.0.0.1:{port}"
    with httpx.Client(base_url=api_url, timeout=20) as client:
        health = client.get("/api/health").json()
        if health["deployment_id"] != deployment or chain.chain_id != 31337 or chain.image_registry.functions.totalImages().call():
            raise RuntimeError("Seeding requires an empty isolated deployment.")
        _, token, _ = _wallet_sign_in(client, api_url, owner_key)
        headers = {"Authorization": f"Bearer {token}"}
        for title, color in [("Demo Ocean", (36, 132, 224)), ("Demo Sunset", (242, 102, 70))]:
            content = make_demo_png(color)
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

    map_image(database, deployment, chain.image_registry.address, 1)


def map_image(database: str, deployment: str, registry: str, image_id: int) -> None:
    with get_connection(database) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE images SET dataset_image_id = 783 WHERE chain_id = 31337 AND deployment_id = %s "
            "AND registry_address = %s AND image_id = %s AND dataset_image_id IS NULL RETURNING image_id",
            (deployment, registry.lower(), image_id),
        )
        assert cur.fetchone(), "Missing synthetic demonstration fixture"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["ready", "serve", "seed", "map", "rescan", "checkpoint"])
    parser.add_argument("--port", type=int, choices=range(8111, 8118), default=8113)
    parser.add_argument("--image", type=int)
    args = parser.parse_args()
    stage = "10r" if args.port >= 8115 else "10d" if args.port >= 8113 else "10c"
    deployment = os.environ.get(f"LAB3_{stage.upper()}_DEPLOYMENT", f"localhost-frontend-lab3-{stage}")
    if not re.fullmatch(rf"localhost-frontend-lab3-{stage}(?:-[a-z0-9]+)?", deployment):
        parser.error("Select an isolated frontend deployment ID")
    if args.action == "ready":
        if stage != "10r":
            parser.error("Readiness profiles require a LAB3-10R port")
        response = httpx.get(f"http://127.0.0.1:{args.port}/api/health", timeout=6, trust_env=False)
        health = response.json()
        code, status, down = {
            8115: (200, "healthy", None),
            8116: (503, "unavailable", "postgresql"),
            8117: (200, "degraded", "ipfs"),
        }[args.port]
        if (response.status_code, health["status"], health["deployment_id"], health["chain_id"]) != (
            code, status, deployment, 31337
        ):
            parser.error("Unexpected health response or deployment")
        for name in ("api", "postgresql", "ipfs", "ethereum_rpc", "ml_model", "oracle"):
            if health["components"][name]["status"] != ("unavailable" if name == down else "healthy"):
                parser.error(f"Unexpected {name} state")
        print(f"{args.port} HTTP {code} {status}")
        return

    stand = STAND.with_name(f"lab3-{stage}")
    config: dict[str, str] = {}
    if stage == "10r" and os.environ.get("LAB3_10R_DIR"):
        stand = Path(os.environ["LAB3_10R_DIR"]).resolve()
        config = {name: os.environ[name] for name in ("TEST_DATABASE_URL", "API_AUTH_SECRET")}
    else:
        _load_env_if_present(ROOT / ".env", config)
    manifest = stand / "local-deployment.json"
    settings = json.loads(manifest.read_text(encoding="utf-8"))
    if settings["chainId"] != 31337:
        parser.error("The fixture requires a local Hardhat deployment manifest")
    database = config["TEST_DATABASE_URL"]
    assert_test_database_url(database)
    if args.action == "serve":
        serve(args.port, deployment, manifest, database, config["API_AUTH_SECRET"])
    elif args.action == "map":
        if stage != "10r" or args.image is None or args.image <= 0:
            parser.error("Provide an uploaded LAB3-10R image ID")
        map_image(database, deployment, settings["contracts"]["ImageRegistry"]["address"], args.image)
    elif args.action == "seed":
        if args.port not in (8111, 8113):
            parser.error("Seed requires the healthy LAB3-10C or LAB3-10D listener")
        seed(args.port, deployment, manifest, database)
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
