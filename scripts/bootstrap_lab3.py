"""Verify a local Compose deployment, start the existing API and seed one demo image."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys

import httpx
from eth_account import Account
from hexbytes import HexBytes
from starlette.responses import JSONResponse

from backend.api.app import create_app
from backend.api.config import ApiConfig, ApiConfigError
from backend.blockchain_client import get_image_record, load_deployment, register_image_on_chain, set_sale
from backend.db import get_connection
from backend.ipfs_client import ipfs_version
from oracle.preparation import load_verified_oracle_forecaster
from scripts.lab3_artifacts import verify_files
from scripts.run_lab3_10d_fixture import map_image
from scripts.seed_demo import make_demo_png


SESSION_PATH = Path("/deployment/chain-instance")
SIGNER_PATH = Path("/oracle-key/signer")
SEED_TITLE = "Lab 3 Synthetic Demo"


def verified_deployment(config: ApiConfig):
    manifest = json.loads(config.deployment_manifest_path.read_text(encoding="utf-8"))
    if config.expected_chain_id != 31337 or manifest["chainInstance"] != SESSION_PATH.read_text(encoding="ascii"):
        raise RuntimeError("Stale or non-local deployment; see the explicit reinitialization procedure.")
    chain = load_deployment(config.deployment_manifest_path, config.repo_root, rpc_url=config.ethereum_rpc_url,
                            load_env_signers=False, timeout=4)
    for details in manifest["contracts"].values():
        address = chain.w3.to_checksum_address(details["address"])
        receipt = chain.w3.eth.get_transaction_receipt(details["txHash"])
        if (
            receipt.status != 1
            or receipt.to is not None
            or receipt.contractAddress != address
            or receipt.blockHash != HexBytes(details["blockHash"])
            or receipt.blockNumber != details["blockNumber"]
            or not chain.w3.eth.get_code(address)
        ):
            raise RuntimeError("Local deployment receipt or bytecode did not match the manifest.")
    key = SIGNER_PATH.read_text(encoding="ascii").strip()
    active = chain.cache_audit_registry.functions.activeOracle().call()
    if Account.from_key(key).address != active or manifest["accounts"]["oracle"] != active:
        raise RuntimeError("Configured local signer does not match the active oracle.")
    return chain, manifest, key


def create_compose_app():
    config = ApiConfig.from_env(load_dotenv=False, allow_degraded_startup=False)
    verify_files(config.artifacts_dir)
    _, manifest, key = verified_deployment(config)
    ipfs_version(config.ipfs_api_url, timeout=4)
    forecaster = load_verified_oracle_forecaster(
        artifacts_dir=config.artifacts_dir, trusted_manifest_path=config.trusted_manifest_path,
    )
    if manifest["chainInstance"] != SESSION_PATH.read_text(encoding="ascii"):
        raise RuntimeError("Hardhat restarted during startup. Check the local deployment.")
    os.environ["ORACLE_PRIVATE_KEY"] = key
    # Strict FastAPI lifespan initializes PostgreSQL and checks the configured chain scope.
    app = create_app(config=config, forecaster=forecaster)
    session = manifest["chainInstance"]

    @app.middleware("http")
    async def reject_restarted_chain(request, call_next):
        try:
            current = SESSION_PATH.read_text(encoding="ascii")
        except OSError:
            current = None
        if current == session:
            return await call_next(request)
        return JSONResponse({"detail": "Local Hardhat restarted. Confirm the new deployment."}, status_code=503)

    return app


def checked_json(client, path, *, payload=None, headers=None, files=None, data=None):
    if payload is None and files is None:
        result = client.get(path, headers=headers)
    else:
        result = client.post(path, json=payload, headers=headers, files=files, data=data)
    if not result.is_success:
        raise RuntimeError(f"{path} returned HTTP {result.status_code}.")
    return result.json()


def sign_in(client, chain, address):
    challenge = checked_json(client, f"/api/auth/nonce?address={address}")
    message = "0x" + challenge["message"].encode().hex()
    signature = chain.w3.manager.request_blocking("personal_sign", [message, address])
    session = checked_json(client, "/api/auth/verify", payload={
        "address": address, "nonce": challenge["nonce"], "signature": signature,
    })
    return {"Authorization": "Bearer " + session["access_token"]}


def seed(config: ApiConfig):
    chain, manifest, _ = verified_deployment(config)
    if os.environ.get("LAB3_DEMO_SEED") == "0":
        print("Empty stack selected for the browser acceptance test.")
        return
    with httpx.Client(base_url=os.environ["LAB3_API_URL"], timeout=30) as client:
        if checked_json(client, "/api/health")["deployment_id"] != config.deployment_id:
            raise RuntimeError("Seed and API are configured for different deployments.")
        owner = manifest["accounts"]["owner"]
        registry = chain.image_registry.address
        content = make_demo_png((36, 132, 224))
        digest = hashlib.sha256(content).digest()

        with get_connection(config.database_url) as conn:
            rows = conn.execute(
                "SELECT image_id, dataset_image_id FROM images WHERE chain_id = 31337 "
                "AND deployment_id = %s AND registry_address = %s AND owner_address = %s AND title = %s",
                (config.deployment_id, registry.lower(), owner.lower(), SEED_TITLE),
            ).fetchall()
        if len(rows) > 1:
            raise RuntimeError("Multiple demo records found in this deployment.")
        if rows:
            image_id = int(rows[0]["image_id"])
            mapping = rows[0]["dataset_image_id"]
            if HexBytes(get_image_record(chain, image_id)["original_hash"]) != digest:
                raise RuntimeError("Existing demo image does not match the original digest.")
        else:
            if chain.image_registry.functions.totalImages().call():
                raise RuntimeError("Deployment is not empty and has no confirmed demo. Review existing registrations.")
            headers = sign_in(client, chain, owner)
            prepared = checked_json(client, "/api/images/prepare", headers=headers,
                                    data={"title": SEED_TITLE}, files={"file": ("demo.png", content, "image/png")})
            if HexBytes(prepared["original_hash"]) != digest:
                raise RuntimeError("Prepared demo image digest was inconsistent.")
            image_id, tx = register_image_on_chain(chain, owner=owner, cid=prepared["cid"], original_hash=digest)
            checked_json(client, "/api/images/confirm", headers=headers,
                         payload={"upload_id": prepared["upload_id"], "tx_hash": tx})
            set_sale(chain, owner=owner, image_id=image_id, price_wei=50_000_000_000_000_000, enabled=True)
            mapping = None
        if mapping is None:
            map_image(config.database_url, config.deployment_id, registry, image_id)
        elif mapping != 783:
            raise RuntimeError("Unexpected dataset mapping on the demo image.")
        trusted = json.loads(config.trusted_manifest_path.read_text(encoding="utf-8"))
        version = bytes.fromhex(trusted["model_sha256"])
        if not chain.cache_audit_registry.functions.isModelRegistered(version).call():
            operator = sign_in(client, chain, manifest["accounts"]["oracle"])
            result = checked_json(client, "/api/oracle/publish", headers=operator, payload={
                "image_id": str(image_id), "mode": "synthetic_demo", "forecast_date": "2026-10-05",
                "should_cache": False, "decision_source": "operator_demo",
            })
            if not result["onchain_confirmed"] or not chain.cache_audit_registry.functions.isModelRegistered(version).call():
                raise RuntimeError("Demo audit did not confirm the production model version.")
        print(f"Verified demo image {image_id} and registered model {trusted['config_id']}.")


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "health":
        try:
            with httpx.Client(base_url="http://127.0.0.1:8000", timeout=6) as client:
                return int(checked_json(client, "/api/health")["status"] != "healthy")
        except (httpx.HTTPError, RuntimeError):
            return 1
    try:
        if action == "serve":
            import uvicorn

            uvicorn.run(create_compose_app(), host="0.0.0.0", port=8000, workers=1)
            return 0
        config = ApiConfig.from_env(load_dotenv=False, allow_degraded_startup=False)
        if action == "seed":
            seed(config)
        elif action == "map-e2e" and len(sys.argv) == 3:
            if os.environ.get("LAB3_DEMO_SEED") != "0":
                raise RuntimeError("E2E mapping requires a dedicated stack started without the demo seed.")
            chain, _, _ = verified_deployment(config)
            image_id = int(sys.argv[2])
            if image_id <= 0:
                raise RuntimeError("E2E requires a registered image ID.")
            map_image(config.database_url, config.deployment_id, chain.image_registry.address, image_id)
        else:
            raise RuntimeError("Expected serve, seed, health or map-e2e.")
    except ApiConfigError as error:
        if str(error).startswith("Deployment manifest not found"):
            print("Local deployment manifest missing. Check the deploy service and volume.", file=sys.stderr)
        else:
            print("Invalid Lab 3 API configuration. Check the local environment and deployment.", file=sys.stderr)
        return 1
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Lab 3 {action} failed ({type(error).__name__}). Check readiness and configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
