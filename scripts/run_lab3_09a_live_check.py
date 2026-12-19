"""Reproducible live HTTP verification script for LAB3-09A (FastAPI + Hardhat + Kubo + PostgreSQL).

Starts dedicated local Hardhat (31337), IPFS Kubo (0.43.1), deploys contracts, launches a real
Uvicorn server (workers=1) serving backend.api.app:create_app, and executes real HTTP requests:
- GET /api/health
- GET /api/auth/nonce
- POST /api/auth/verify (with real EIP-191 signature from local Hardhat account)
- GET /api/auth/me (authorized + unauthorized 401 check)
- GET /docs
- GET /openapi.json

Sanitization: NEVER prints Bearer tokens, private keys, or database passwords.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct
from web3 import Web3

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.blockchain_client import LOCAL_CHAIN_ID
from backend.db import get_connection
from backend.db.connection import assert_connected_to_test_database, assert_test_database_url
from scripts.run_lab3_07_live_suite import (
    _is_hardhat_up,
    _is_http_up,
    _load_env_if_present,
    _npm_cmd,
    _resolve_ipfs_binary,
    _run_step,
    _terminate_owned_proc,
    _wait_until,
    check_external_services_guard,
)



def _configure_local_api_check(env: dict[str, str], manifest: Path) -> str:
    db_url = env.get("TEST_DATABASE_URL", "").strip()
    params = assert_test_database_url(db_url, working_database_url=env.get("DATABASE_URL"))
    if params["dbname"] != "image_storage_test" or params.get("host") not in {"localhost", "127.0.0.1", "::1"}:
        raise RuntimeError("The API check requires the local image_storage_test database")
    with get_connection(db_url) as conn:
        assert_connected_to_test_database(
            conn, expected_db_name=params["dbname"], expected_user=params["user"], working_database_url=env.get("DATABASE_URL")
        )
    env.update(
        DATABASE_URL=db_url,
        API_NETWORK="localhost",
        EXPECTED_CHAIN_ID=str(LOCAL_CHAIN_ID),
        ETHEREUM_RPC_URL="http://127.0.0.1:8545",
        IPFS_API_URL="http://127.0.0.1:5001/api/v0",
        DEPLOYMENT_MANIFEST_PATH=str(manifest),
        LOCAL_DEPLOYMENT_OUTPUT=str(manifest),
        OPERATOR_ADDRESSES="",
    )
    env.setdefault("IPFS_PATH", str(REPO_ROOT / "runtime" / "ipfs"))
    return db_url


def _local_hardhat_keys(port: int = 8545) -> list[str]:
    """Load the installed Hardhat defaults in memory and verify them against the local test node."""
    w3 = Web3(Web3.HTTPProvider(f"http://127.0.0.1:{port}", request_kwargs={"timeout": 3.0}))
    if w3.eth.chain_id != LOCAL_CHAIN_ID:
        raise RuntimeError("Local API checks require Hardhat chain ID 31337")
    accounts = w3.eth.accounts[:6]
    command = (
        'import { EDR_NETWORK_DEFAULT_PRIVATE_KEYS as keys } from '
        '"./node_modules/hardhat/dist/src/internal/builtin-plugins/network-manager/edr/edr-constants.js"; '
        'process.stdout.write(JSON.stringify(keys.slice(0, 6)));'
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", command],
        cwd=REPO_ROOT / "contracts", capture_output=True, text=True, check=True,
    )
    keys = json.loads(result.stdout)
    if len(accounts) != 6 or [Account.from_key(key).address for key in keys] != accounts:
        raise RuntimeError("The active localhost node does not use the expected Hardhat fixture accounts")
    return keys


def _probe_live_api(base_url: str, *, buyer_key: str, oracle_key: str) -> dict[str, Any]:
    buyer_acct = Account.from_key(buyer_key)
    oracle_acct = Account.from_key(oracle_key)

    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        # 1. GET /api/health
        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200, f"/api/health failed: {health_resp.status_code} {health_resp.text}"
        health_body = health_resp.json()
        assert health_body["status"] == "healthy", f"Expected healthy, got: {health_body}"

        # 2. GET /docs & GET /openapi.json
        docs_resp = client.get("/docs")
        assert docs_resp.status_code == 200 and "swagger-ui" in docs_resp.text.lower()
        openapi_resp = client.get("/openapi.json")
        assert openapi_resp.status_code == 200
        openapi_spec = openapi_resp.json()
        assert openapi_spec["openapi"].startswith("3.")
        assert "/api/health" in openapi_spec["paths"]
        assert "/api/auth/me" in openapi_spec["paths"]

        # 3. GET /api/auth/me without token -> 401
        unauth_me = client.get("/api/auth/me")
        assert unauth_me.status_code == 401

        # 4. Regular Hardhat user (buyer): nonce -> EIP-191 sign -> verify -> /api/auth/me -> replay 401
        nonce_u = client.get("/api/auth/nonce", params={"address": buyer_acct.address})
        assert nonce_u.status_code == 200
        ndata_u = nonce_u.json()
        sig_u = buyer_acct.sign_message(encode_defunct(text=ndata_u["message"])).signature.hex()
        if not sig_u.startswith("0x"):
            sig_u = "0x" + sig_u

        verify_u = client.post(
            "/api/auth/verify",
            json={"address": buyer_acct.address, "signature": sig_u, "nonce": ndata_u["nonce"]},
        )
        assert verify_u.status_code == 200, verify_u.text
        vdata_u = verify_u.json()
        token_u = vdata_u["access_token"]
        assert vdata_u["roles"] == ["user"] and vdata_u["is_operator"] is False

        me_u = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_u}"})
        assert me_u.status_code == 200
        me_u_body = me_u.json()
        assert me_u_body["address"] == buyer_acct.address and me_u_body["is_operator"] is False

        replay_u = client.post(
            "/api/auth/verify",
            json={"address": buyer_acct.address, "signature": sig_u, "nonce": ndata_u["nonce"]},
        )
        assert replay_u.status_code == 401 and replay_u.json()["code"] == "nonce_reused"

        # 5. On-chain ORACLE_ROLE Hardhat account: nonce -> sign -> verify -> /api/auth/me (is_operator=True)
        nonce_o = client.get("/api/auth/nonce", params={"address": oracle_acct.address})
        assert nonce_o.status_code == 200
        ndata_o = nonce_o.json()
        sig_o = oracle_acct.sign_message(encode_defunct(text=ndata_o["message"])).signature.hex()
        if not sig_o.startswith("0x"):
            sig_o = "0x" + sig_o

        verify_o = client.post(
            "/api/auth/verify",
            json={"address": oracle_acct.address, "signature": sig_o, "nonce": ndata_o["nonce"]},
        )
        assert verify_o.status_code == 200, verify_o.text
        vdata_o = verify_o.json()
        token_o = vdata_o["access_token"]
        assert "operator" in vdata_o["roles"] and vdata_o["is_operator"] is True

        me_o = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_o}"})
        assert me_o.status_code == 200 and me_o.json()["is_operator"] is True

    return {
        "api_base_url": base_url,
        "swagger_ui_url": f"{base_url}/docs",
        "openapi_url": f"{base_url}/openapi.json",
        "openapi_version": openapi_spec["openapi"],
        "openapi_paths": sorted(openapi_spec["paths"].keys()),
        "health": health_body,
        "unauthorized_me_status": unauth_me.status_code,
        "regular_user_auth": {
            "address": me_u_body["address"],
            "nonce_length": len(ndata_u["nonce"]),
            "verify_status": verify_u.status_code,
            "me_status": me_u.status_code,
            "roles": me_u_body["roles"],
            "is_operator": me_u_body["is_operator"],
            "replay_status": replay_u.status_code,
            "replay_code": replay_u.json()["code"],
            "bearer_token_redacted": "<REDACTED>",
        },
        "onchain_operator_auth": {
            "address": me_o.json()["address"],
            "verify_status": verify_o.status_code,
            "me_status": me_o.status_code,
            "roles": me_o.json()["roles"],
            "is_operator": me_o.json()["is_operator"],
            "bearer_token_redacted": "<REDACTED>",
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Live HTTP verification for LAB3-09A (FastAPI + Hardhat + Kubo + PostgreSQL)."
    )
    parser.add_argument("--port", type=int, default=8000, help="Local port for Uvicorn server (default: 8000)")
    parser.add_argument(
        "--allow-existing-services",
        action="store_true",
        help="Allow running against already-running local Hardhat/IPFS services.",
    )
    parser.add_argument(
        "--evidence-path",
        type=Path,
        default=REPO_ROOT / "runtime" / "api" / "lab3_09a_live_evidence.json",
    )
    args = parser.parse_args(argv)

    env = os.environ.copy()
    _load_env_if_present(REPO_ROOT / "runtime" / "pg_local.env", env)
    _load_env_if_present(REPO_ROOT / ".env", env)
    run_id = secrets.token_hex(8)
    manifest = REPO_ROOT / "runtime" / "api" / f"lab3_09a_local_{run_id}.json"
    _configure_local_api_check(env, manifest)
    env["DEPLOYMENT_ID"] = f"localhost-e2e09a-{run_id}"
    env["API_AUTH_SECRET"] = secrets.token_hex(32)
    env["API_WORKERS"] = "1"
    env["API_PORT"] = str(args.port)

    ipfs_already = _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True)
    hardhat_already = _is_hardhat_up("http://127.0.0.1:8545")
    check_external_services_guard(
        ipfs_running=ipfs_already,
        hardhat_running=hardhat_already,
        allow_existing_services=args.allow_existing_services,
    )

    ipfs_proc: subprocess.Popen[str] | None = None
    hh_proc: subprocess.Popen[str] | None = None
    api_proc: subprocess.Popen[str] | None = None
    python_exe = sys.executable

    try:
        if not ipfs_already:
            ipfs_bin = _resolve_ipfs_binary(REPO_ROOT)
            ipfs_proc = subprocess.Popen(
                [ipfs_bin, "daemon"],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            _wait_until(
                lambda: _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True),
                "IPFS Kubo",
                timeout=30.0,
            )

        if not hardhat_already:
            hh_proc = subprocess.Popen(
                ["node", "node_modules/hardhat/dist/src/cli.js", "node", "--hostname", "127.0.0.1", "--port", "8545"],
                cwd=str(REPO_ROOT / "contracts"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            _wait_until(lambda: _is_hardhat_up("http://127.0.0.1:8545"), "Hardhat Network", timeout=30.0)

        _, _, _, oracle_key, _, buyer_key = _local_hardhat_keys()
        env["ORACLE_PRIVATE_KEY"] = oracle_key
        _run_step(
            _npm_cmd(["--prefix", "contracts", "run", "deploy:local"]),
            cwd=REPO_ROOT,
            env=env,
            label="deploy:local",
        )

        base_url = f"http://127.0.0.1:{args.port}"
        api_log_path = REPO_ROOT / "runtime" / "api" / "uvicorn_live_check.log"
        api_log_path.parent.mkdir(parents=True, exist_ok=True)
        api_log_file = api_log_path.open("w", encoding="utf-8")
        try:
            api_proc = subprocess.Popen(
                [
                    python_exe,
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
                stdout=api_log_file,
                stderr=subprocess.STDOUT,
                text=True,
            )
            _wait_until(
                lambda: _is_http_up(f"{base_url}/openapi.json", post=False),
                f"FastAPI Uvicorn ({base_url})",
                timeout=25.0,
            )

            evidence = _probe_live_api(base_url, buyer_key=buyer_key, oracle_key=oracle_key)
            args.evidence_path.parent.mkdir(parents=True, exist_ok=True)
            args.evidence_path.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print("=== LAB3-09A Live HTTP Verification ===")
            print(json.dumps(evidence, indent=2, ensure_ascii=False))
            print(f"Saved sanitized evidence to {args.evidence_path}")
            return 0
        finally:
            _terminate_owned_proc(api_proc)
            api_proc = None
            api_log_file.close()
    finally:
        _terminate_owned_proc(api_proc)
        _terminate_owned_proc(hh_proc)
        _terminate_owned_proc(ipfs_proc)
        manifest.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
