"""Reproducible 16-step live HTTP end-to-end verification for LAB3-09D (Event Indexer + Notifications).

Starts isolated local IPFS Kubo, Hardhat Network (chainId=31337), deploys contracts, launches real
FastAPI/Uvicorn (--workers 1) with the background Event Indexer against PostgreSQL 18, performs REAL
local contract transactions (register, setSale, buyAccess, revokeAccess, publishAudit through the
OracleService, suspendImage) and verifies automatic notifications through the HTTP API only.
Sanitized evidence (zero Bearer tokens / keys / secrets) is saved to
runtime/api/lab3_09d_live_e2e_evidence.json. Local Hardhat test accounts ONLY - never Sepolia.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TextIO

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.blockchain_client import (  # noqa: E402
    LOCAL_CHAIN_ID,
    buy_access,
    load_deployment,
    load_env_file,
    register_image_on_chain,
    revoke_access,
    set_sale,
    suspend_image,
)
from backend.db import get_connection  # noqa: E402
from backend.db.connection import assert_connected_to_test_database, assert_test_database_url  # noqa: E402
from scripts.run_lab3_07_live_suite import _is_hardhat_up, _is_http_up, _npm_cmd, _wait_until  # noqa: E402

PRICE_WEI = 10_000_000_000_000_000  # 0.01 ETH


def _kill_tree(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        proc.wait(timeout=10)
    else:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _require_free_ports(ports: tuple[int, ...]) -> None:
    for port in ports:
        with socket.socket() as sock:
            sock.settimeout(1)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                raise RuntimeError(f"Local port {port} is already in use")


def _collect_hardhat_keys(output: TextIO, keys: list[str]) -> None:
    # Keep only the fixture accounts needed by the local deployment. Drain the node output without logging it.
    with output:
        for line in output:
            label, _, value = line.strip().partition(":")
            if label == "Private Key" and len(keys) < 6:
                keys.append(value.strip())


def _make_demo_png() -> bytes:
    img = Image.new("RGB", (64, 48), color=(99, 102, 241))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _wallet_sign_in(client: httpx.Client, base_url: str, private_key: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    acct = Account.from_key(private_key)
    nonce = client.get(f"{base_url}/api/auth/nonce", params={"address": acct.address}).json()
    signed = Account.sign_message(encode_defunct(text=nonce["message"]), private_key=private_key)
    ver = client.post(
        f"{base_url}/api/auth/verify",
        json={
            "address": acct.address,
            "signature": "0x" + signed.signature.hex().removeprefix("0x"),
            "nonce": nonce["nonce"],
        },
    )
    ver.raise_for_status()
    data = ver.json()
    return acct.address, {"Authorization": f"Bearer {data['access_token']}"}, data


def _wait_for(predicate: Callable[[], Any], what: str, timeout: float = 30.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.4)
    raise AssertionError(f"Timed out waiting for: {what}")


def _feed(client: httpx.Client, base_url: str, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    resp = client.get(f"{base_url}/api/notifications", headers=headers, params={"limit": 200, **params})
    resp.raise_for_status()
    return resp.json()


def _find(feed: dict[str, Any], event_name: str) -> list[dict[str, Any]]:
    return [i for i in feed["items"] if i["event_name"] == event_name]


def _checkpoints(db_url: str, deployment_id: str) -> dict[str, int]:
    with get_connection(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT contract_address, last_synced_block FROM chain_sync_state "
                "WHERE chain_id = 31337 AND deployment_id = %s ORDER BY contract_address",
                (deployment_id,),
            )
            return {r["contract_address"]: int(r["last_synced_block"]) for r in cur.fetchall()}


def _row_counts(db_url: str, deployment_id: str) -> tuple[int, int]:
    with get_connection(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n, count(DISTINCT (contract_address, tx_hash, log_index, recipient_address)) AS d "
                "FROM notifications WHERE chain_id = 31337 AND deployment_id = %s",
                (deployment_id,),
            )
            row = cur.fetchone()
    return int(row["n"]), int(row["d"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Run LAB3-09D 16-step live HTTP E2E verification.")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    load_env_file(REPO_ROOT / ".env")
    db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    params = assert_test_database_url(db_url)
    if params["dbname"] != "image_storage_test" or params.get("host") not in {"localhost", "127.0.0.1", "::1"}:
        raise RuntimeError("The E2E requires the local image_storage_test database")
    with get_connection(db_url) as conn:
        assert_connected_to_test_database(conn, expected_db_name=params["dbname"], expected_user=params["user"])

    _require_free_ports((args.port, 5001, 8545))
    base_url = f"http://127.0.0.1:{args.port}"
    run_id = secrets.token_hex(8)
    deployment_id = f"localhost-e2e09d-{run_id}"
    runtime_api = (REPO_ROOT / "runtime" / "api").resolve()
    if not runtime_api.is_relative_to(REPO_ROOT):
        raise RuntimeError("The E2E runtime directory must be inside the project")
    runtime_api.mkdir(parents=True, exist_ok=True)
    run_dir = tempfile.TemporaryDirectory(prefix="lab3_09d_e2e_", dir=runtime_api)
    e2e_root = Path(run_dir.name)
    manifest_path = e2e_root / "local-deployment.json"
    uvicorn_log_path = REPO_ROOT / "runtime" / "api" / "uvicorn_lab3_09d_e2e.log"
    rpc_url = "http://127.0.0.1:8545"
    ipfs_url = "http://127.0.0.1:5001/api/v0"

    env = os.environ.copy()
    env.update(
        DATABASE_URL=db_url,
        API_HOST="127.0.0.1",
        API_PORT=str(args.port),
        API_WORKERS="1",
        API_NETWORK="localhost",
        EXPECTED_CHAIN_ID=str(LOCAL_CHAIN_ID),
        ETHEREUM_RPC_URL=rpc_url,
        IPFS_API_URL=ipfs_url,
        IPFS_PATH=str(e2e_root / "ipfs"),
        DEPLOYMENT_ID=deployment_id,
        DEPLOYMENT_MANIFEST_PATH=str(manifest_path),
        LOCAL_DEPLOYMENT_OUTPUT=str(manifest_path),
        COLD_STORAGE_DIR=str((e2e_root / "cold").resolve()),
        FILE_KEYS_DIR=str((e2e_root / "keys").resolve()),
        ORACLE_ARTIFACTS_DIR=str((e2e_root / "oracle").resolve()),
        API_AUTH_SECRET=f"LiveE2E09D_Secret_{secrets.token_hex(24)}",
        EVENT_INDEXER_ENABLED="true",
        INDEXER_POLL_INTERVAL_SECONDS="1",
        OPERATOR_ADDRESSES="",
        NO_COLOR="1",
    )

    ipfs_proc: subprocess.Popen[Any] | None = None
    hh_proc: subprocess.Popen[Any] | None = None
    api_proc: subprocess.Popen[Any] | None = None
    log_fh = None

    def start_api() -> None:
        nonlocal log_fh, api_proc
        if log_fh is None:
            log_fh = open(uvicorn_log_path, "wb")
        api_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "backend.api.app:create_app", "--factory",
             "--host", "127.0.0.1", "--port", str(args.port), "--workers", "1"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=log_fh,
            stderr=log_fh,
        )
        _wait_until(lambda: _is_http_up(f"{base_url}/openapi.json"), "FastAPI Uvicorn", 30)

    try:
        for sub in ("cold", "keys", "oracle"):
            (e2e_root / sub).mkdir()
        kubo = REPO_ROOT / "runtime" / "tools" / "kubo" / ("ipfs.exe" if os.name == "nt" else "ipfs")
        subprocess.run([str(kubo), "init", "--profile=test"], env=env, stdout=subprocess.DEVNULL, check=True)
        subprocess.run([str(kubo), "config", "Addresses.API", "/ip4/127.0.0.1/tcp/5001"], env=env, check=True)
        subprocess.run([str(kubo), "config", "--json", "Addresses.Gateway", "[]"], env=env, check=True)
        ipfs_proc = subprocess.Popen([str(kubo), "--offline", "daemon"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _wait_until(lambda: ipfs_proc.poll() is None and _is_http_up(f"{ipfs_url}/version", post=True), "IPFS Kubo", 45)
        hh_proc = subprocess.Popen(
            _npm_cmd(["--prefix", "contracts", "run", "node", "--", "--hostname", "127.0.0.1", "--chain-id", str(LOCAL_CHAIN_ID)]),
            cwd=str(REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
        )
        assert hh_proc.stdout is not None
        keys: list[str] = []
        threading.Thread(target=_collect_hardhat_keys, args=(hh_proc.stdout, keys), daemon=True).start()
        _wait_until(lambda: hh_proc.poll() is None and len(keys) == 6 and _is_hardhat_up(rpc_url), "Hardhat Network", 45)
        _, admin_key, _, oracle_key, owner_key, buyer_key = keys
        env["ORACLE_PRIVATE_KEY"] = oracle_key
        sensitive_values = tuple(value.encode() for value in (*keys, db_url, env["API_AUTH_SECRET"]))

        def check_response_secrets(response: httpx.Response) -> None:
            response.read()
            assert not any(value in response.content for value in sensitive_values), "Sensitive value in HTTP response"
            authorization = response.request.headers.get("Authorization")
            if authorization:
                token = authorization.split(" ", 1)[1].encode()
                assert token not in response.content, "Bearer session echoed in HTTP response"

        print("=== deploy:local ===")
        subprocess.run(_npm_cmd(["--prefix", "contracts", "run", "deploy:local"]), cwd=str(REPO_ROOT), env=env, check=True)

        owner_acct = Account.from_key(owner_key)
        buyer_acct = Account.from_key(buyer_key)
        ext_ctx = load_deployment(
            manifest_path,
            REPO_ROOT,
            rpc_url=rpc_url,
            load_env_signers=False,
            signer_keys={owner_acct.address.lower(): owner_key, buyer_acct.address.lower(): buyer_key},
        )
        assert ext_ctx.chain_id == LOCAL_CHAIN_ID
        start_api()
        reg_addr_lower = ext_ctx.image_registry.address.lower()
        raw_png = _make_demo_png()

        with httpx.Client(timeout=60.0, event_hooks={"response": [check_response_secrets]}) as client:
            assert client.get(f"{base_url}/docs").status_code == 200
            openapi = client.get(f"{base_url}/openapi.json").json()
            operations = sum(1 for item in openapi["paths"].values() for m in item if m in {"get", "post", "put", "delete"})
            assert operations == 25, operations

            # Step 1: owner + buyer + operators authenticate (real EIP-191 signatures).
            owner_addr, owner_h, _ = _wallet_sign_in(client, base_url, owner_key)
            buyer_addr, buyer_h, _ = _wallet_sign_in(client, base_url, buyer_key)
            admin_addr, admin_h, admin_v = _wallet_sign_in(client, base_url, admin_key)
            oracle_addr, oracle_h, oracle_v = _wallet_sign_in(client, base_url, oracle_key)
            assert admin_v["is_operator"] and oracle_v["is_operator"]
            assert client.get(f"{base_url}/api/notifications").status_code == 401
            cp_start = _checkpoints(db_url, deployment_id)

            # Step 2: register one image (prepare -> real wallet tx -> confirm).
            prep = client.post(
                f"{base_url}/api/images/prepare", headers=owner_h,
                files={"file": ("e2e09d.png", raw_png, "image/png")}, data={"title": "Lab 3 Notifications Demo"},
            )
            assert prep.status_code == 201, prep.text
            pdata = prep.json()
            image_id, reg_tx = register_image_on_chain(
                ext_ctx, owner=owner_addr, cid=pdata["cid"],
                original_hash=bytes.fromhex(pdata["original_hash"].removeprefix("0x")),
            )
            conf = client.post(f"{base_url}/api/images/confirm", headers=owner_h, json={"upload_id": pdata["upload_id"], "tx_hash": reg_tx})
            assert conf.status_code == 200, conf.text
            with get_connection(db_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE images SET dataset_image_id = 783 WHERE chain_id = 31337 AND deployment_id = %s "
                        "AND registry_address = %s AND image_id = %s",
                        (deployment_id, reg_addr_lower, image_id),
                    )

            # Step 3: owner configures the sale. Step 4: buyer purchases access with a local wallet.
            sale_tx = set_sale(ext_ctx, owner_addr, image_id, PRICE_WEI, True)
            buy_tx = buy_access(ext_ctx, buyer_addr, image_id, PRICE_WEI, int(time.time()) + 3600)

            # Step 5: the real AccessPurchased event of the purchase receipt.
            receipt = ext_ctx.w3.eth.get_transaction_receipt(buy_tx)
            purchased_logs = ext_ctx.access_payment.events.AccessPurchased().process_receipt(receipt)
            assert len(purchased_logs) == 1
            real_log_index = int(purchased_logs[0]["logIndex"])
            real_block = int(receipt["blockNumber"])
            assert purchased_logs[0]["args"]["priceWei"] == PRICE_WEI

            # Steps 6-7: the background indexer automatically notifies the OWNER (no manual call).
            owner_feed = _wait_for(lambda: (f := _feed(client, base_url, owner_h)) and _find(f, "AccessPurchased") and f, "owner AccessPurchased")
            owner_n = _find(owner_feed, "AccessPurchased")[0]
            assert owner_n["tx_hash"] == buy_tx and owner_n["log_index"] == real_log_index
            assert owner_n["block_number"] == real_block and owner_n["image_id"] == str(image_id)
            assert owner_n["payload"]["args"]["priceWei"] == str(PRICE_WEI) and owner_n["is_read"] is False

            # Step 8: the BUYER receives its own notification for the same event.
            buyer_feed = _wait_for(lambda: (f := _feed(client, base_url, buyer_h)) and _find(f, "AccessPurchased") and f, "buyer AccessPurchased")
            buyer_n = _find(buyer_feed, "AccessPurchased")[0]
            assert buyer_n["tx_hash"] == buy_tx and buyer_n["notification_id"] != owner_n["notification_id"]

            # Step 9: isolation - operators never receive the purchase; users never see each other's ids.
            admin_feed = _feed(client, base_url, admin_h)
            assert not _find(admin_feed, "AccessPurchased")
            owner_ids = {i["notification_id"] for i in owner_feed["items"]}
            assert buyer_n["notification_id"] not in owner_ids

            # Step 10: exact unread counters.
            owner_unread = owner_feed["unread_count"]
            buyer_unread = buyer_feed["unread_count"]
            assert owner_unread == 1 and buyer_unread == 1, (owner_unread, buyer_unread)

            # Step 11: mark ONE read (own) - idempotent; the buyer cannot touch the owner's notification (404).
            r1 = client.post(f"{base_url}/api/notifications/{owner_n['notification_id']}/read", headers=owner_h)
            r2 = client.post(f"{base_url}/api/notifications/{owner_n['notification_id']}/read", headers=owner_h)
            idor = client.post(f"{base_url}/api/notifications/{owner_n['notification_id']}/read", headers=buyer_h)
            assert r1.status_code == r2.status_code == 200 and r2.json()["is_read"] is True and idor.status_code == 404
            assert _feed(client, base_url, owner_h)["unread_count"] == 0
            assert _feed(client, base_url, buyer_h)["unread_count"] == 1

            # Step 12: mark ALL (buyer only) - owner state unchanged, history retained.
            ra = client.post(f"{base_url}/api/notifications/read-all", headers=buyer_h)
            assert ra.status_code == 200 and ra.json() == {"marked_read": 1, "unread_count": 0}
            assert len(_feed(client, base_url, buyer_h)["items"]) == 1

            # Step 13: revoke access -> the affected user gets AccessRevoked.
            revoke_tx = revoke_access(ext_ctx, owner_addr, image_id, buyer_addr)
            revoked_feed = _wait_for(lambda: (f := _feed(client, base_url, buyer_h)) and _find(f, "AccessRevoked") and f, "buyer AccessRevoked")
            revoked_n = _find(revoked_feed, "AccessRevoked")[0]
            assert revoked_n["tx_hash"] == revoke_tx and revoked_n["is_read"] is False and revoked_feed["unread_count"] == 1

            # Step 14: existing OracleService publishes an audit -> operator notifications (admin + active oracle).
            pred = client.post(
                f"{base_url}/api/ml/predict", headers=admin_h,
                json={"image_id": image_id, "mode": "synthetic_demo", "forecast_date": "2026-10-05", "dataset_image_id": 783},
            )
            assert pred.status_code == 200, pred.text
            plan = client.post(
                f"{base_url}/api/cache/plan/execute", headers=admin_h,
                json={"mode": "synthetic_demo", "forecast_date": "2026-10-05",
                      "explicit_prefetch_budget_bytes": int(pdata["encrypted_size_bytes"]) * 2},
            )
            assert plan.status_code == 200 and plan.json()["fallback_mode"] is False, plan.text
            pub = client.post(
                f"{base_url}/api/oracle/publish", headers=admin_h,
                json={
                    "image_id": image_id,
                    "existing_forecast_id": pred.json()["forecast_id"],
                    "process_immediately": True,
                },
            )
            assert pub.status_code == 200 and pub.json()["onchain_confirmed"] is True, pub.text
            audit_id = int(pub.json()["job"]["audit_id"])
            audit_tx = pub.json()["job"]["tx_hash"]
            op_feeds = {}
            for label, headers in (("admin", admin_h), ("oracle", oracle_h)):
                feed = _wait_for(
                    lambda h=headers: (f := _feed(client, base_url, h)) and _find(f, "AuditPublished") and _find(f, "ModelVersionRegistered") and f,
                    f"{label} operator notifications",
                )
                op_feeds[label] = feed
                pub_n = _find(feed, "AuditPublished")[0]
                assert pub_n["audit_id"] == str(audit_id) and pub_n["tx_hash"] == audit_tx
                assert pub_n["payload"]["args"]["modelVersion"].startswith("0x")
            assert not _find(_feed(client, base_url, owner_h), "AuditPublished")  # regular owner is not an operator

            # Step 15: forced re-scan from the deployment block produces NO duplicates.
            before_n, before_d = _row_counts(db_url, deployment_id)
            cp_before_rescan = _checkpoints(db_url, deployment_id)
            with get_connection(db_url) as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM chain_sync_state WHERE chain_id = 31337 AND deployment_id = %s", (deployment_id,))
            cp_after_rescan = _wait_for(lambda: (c := _checkpoints(db_url, deployment_id)) and len(c) == 3 and c, "checkpoint rebuilt")
            time.sleep(2)
            after_n, after_d = _row_counts(db_url, deployment_id)
            assert before_n == before_d == after_n == after_d, (before_n, before_d, after_n, after_d)
            assert min(cp_after_rescan.values()) >= min(cp_before_rescan.values())

            # Step 16: restart the whole API (indexer included): it resumes from the saved checkpoint.
            cp_before_restart = _checkpoints(db_url, deployment_id)
            _kill_tree(api_proc)
            api_proc = None
            time.sleep(1)
            suspend_tx = suspend_image(ext_ctx, owner_addr, image_id)  # event while the API is DOWN
            start_api()
            owner_h2 = _wallet_sign_in(client, base_url, owner_key)[1]
            status_feed = _wait_for(
                lambda: (f := _feed(client, base_url, owner_h2)) and _find(f, "ImageStatusChanged") and f, "ImageStatusChanged after restart"
            )
            status_n = _find(status_feed, "ImageStatusChanged")[0]
            assert status_n["tx_hash"] == suspend_tx
            assert status_n["payload"]["args"]["previousStatus"] == "Active" and status_n["payload"]["args"]["newStatus"] == "Suspended"
            time.sleep(2)
            cp_after_restart = _checkpoints(db_url, deployment_id)
            final_n, final_d = _row_counts(db_url, deployment_id)
            assert final_n == final_d == after_n + 1
            assert all(cp_after_restart[a] > cp_before_restart[a] for a in cp_before_restart if a != ext_ctx.cache_audit_registry.address.lower())

        evidence = {
            "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "deployment_id": deployment_id,
            "chain_id": ext_ctx.chain_id,
            "postgresql_database": params["dbname"],
            "openapi_operations": operations,
            "swagger_ui_url": f"{base_url}/docs",
            "step_01_auth": {"owner": owner_addr, "buyer": buyer_addr, "admin": admin_addr, "oracle": oracle_addr,
                             "unauthenticated_status": 401, "tokens": "<REDACTED>", "checkpoints_at_start": cp_start},
            "step_02_03_setup": {"image_id": image_id, "register_tx": reg_tx, "set_sale_tx": sale_tx},
            "step_04_05_real_event": {"buy_tx": buy_tx, "block_number": real_block, "log_index": real_log_index,
                                      "price_wei": str(PRICE_WEI)},
            "step_06_07_owner_notification": {k: owner_n[k] for k in ("notification_id", "event_name", "tx_hash", "log_index", "block_number", "image_id")},
            "step_08_buyer_notification": {k: buyer_n[k] for k in ("notification_id", "event_name", "tx_hash", "log_index", "block_number")},
            "step_09_isolation": {"operator_sees_purchase": False, "ids_disjoint": True},
            "step_10_unread": {"owner": owner_unread, "buyer": buyer_unread},
            "step_11_mark_one": {"first": r1.status_code, "repeat": r2.status_code, "foreign_idor_status": idor.status_code, "owner_unread_after": 0, "buyer_unread_after": 1},
            "step_12_mark_all": {"status": ra.status_code, "body": ra.json()},
            "step_13_revoke": {"revoke_tx": revoke_tx, "notification_id": revoked_n["notification_id"], "log_index": revoked_n["log_index"], "unread": revoked_feed["unread_count"]},
            "step_14_oracle_operators": {
                "audit_id": audit_id, "audit_tx": audit_tx,
                "admin_notification_ids": {e: _find(op_feeds["admin"], e)[0]["notification_id"] for e in ("AuditPublished", "ModelVersionRegistered")},
                "oracle_notification_ids": {e: _find(op_feeds["oracle"], e)[0]["notification_id"] for e in ("AuditPublished", "ModelVersionRegistered")},
            },
            "step_15_rescan": {"rows_before": before_n, "rows_after": after_n, "distinct_after": after_d,
                               "checkpoints_before": cp_before_rescan, "checkpoints_after": cp_after_rescan},
            "step_16_restart": {"suspend_tx_while_api_down": suspend_tx, "notification_id": status_n["notification_id"],
                                "log_index": status_n["log_index"], "checkpoints_before": cp_before_restart,
                                "checkpoints_after": cp_after_restart, "rows_final": final_n, "distinct_final": final_d},
        }
    finally:
        _kill_tree(api_proc)
        if log_fh is not None:
            try:
                log_fh.close()
            except Exception:
                pass
        _kill_tree(hh_proc)
        _kill_tree(ipfs_proc)
        if e2e_root.resolve().parent == runtime_api:
            run_dir.cleanup()

    out_path = runtime_api / "lab3_09d_live_e2e_evidence.json"
    out_path.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print("\n=== LAB3-09D Live 16-Step HTTP E2E Verification ===")
    print(json.dumps(evidence, indent=2))
    print(f"Saved sanitized evidence to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
