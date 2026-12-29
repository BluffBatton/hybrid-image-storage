"""Reproducible 17-step live HTTP end-to-end verification for LAB3-09C.

Starts isolated local IPFS Kubo 0.43.1, Hardhat Network (chainId=31337), deploys contracts,
launches real FastAPI/Uvicorn (--workers 1) against PostgreSQL 18, executes all 17 steps of
the ML/SHAP, Cache Planner, RAMCache, OracleService, and Audit verification lifecycle,
saves sanitized evidence to runtime/api/lab3_09c_live_e2e_evidence.json (zero tokens/keys),
and tears down all spawned processes cleanly.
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
    load_deployment,
    load_env_file,
    register_image_on_chain,
)
from backend.db import get_connection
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
    img = Image.new("RGB", (64, 48), color=(99, 102, 241))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _wallet_sign_in(client: httpx.Client, base_url: str, private_key: str) -> tuple[str, str, dict[str, Any]]:
    acct = Account.from_key(private_key)
    ndata = client.get(f"{base_url}/api/auth/nonce", params={"address": acct.address}).json()
    signed = Account.sign_message(encode_defunct(text=ndata["message"]), private_key=private_key)
    sig_hex = "0x" + signed.signature.hex().removeprefix("0x")
    ver = client.post(
        f"{base_url}/api/auth/verify",
        json={"address": acct.address, "signature": sig_hex, "nonce": ndata["nonce"]},
    )
    ver.raise_for_status()
    vdata = ver.json()
    return acct.address, str(vdata["access_token"]), vdata


def main() -> int:
    parser = argparse.ArgumentParser(description="Run LAB3-09C 17-step live HTTP E2E verification.")
    parser.add_argument("--port", type=int, default=8000, help="Local port for Uvicorn API server.")
    parser.add_argument(
        "--allow-existing-services",
        action="store_true",
        help="Reuse already-running local Hardhat (8545) / IPFS (5001).",
    )
    args = parser.parse_args()

    load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    load_env_file(REPO_ROOT / ".env")

    base_url = f"http://127.0.0.1:{args.port}"
    e2e_root = REPO_ROOT / "runtime" / "api" / f"lab3_09c_e2e_{secrets.token_hex(4)}"
    cold_dir = e2e_root / "cold"
    keys_dir = e2e_root / "keys"
    oracle_dir = e2e_root / "oracle"
    for d in (cold_dir, keys_dir, oracle_dir):
        d.mkdir(parents=True, exist_ok=True)

    uvicorn_log_path = REPO_ROOT / "runtime" / "api" / "uvicorn_lab3_09c_e2e.log"
    uvicorn_log_path.parent.mkdir(parents=True, exist_ok=True)

    ipfs_up = _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True)
    hh_up = _is_hardhat_up("http://127.0.0.1:8545")
    if (ipfs_up or hh_up) and not args.allow_existing_services:
        raise RuntimeError(
            "Local IPFS (5001) or Hardhat (8545) is already running; pass --allow-existing-services to reuse."
        )

    env = os.environ.copy()
    manifest = e2e_root / "local-deployment.json"
    db_url = _configure_local_api_check(env, manifest)
    env["API_HOST"] = "127.0.0.1"
    env["API_PORT"] = str(args.port)
    env["API_WORKERS"] = "1"
    env["API_NETWORK"] = "localhost"
    env["COLD_STORAGE_DIR"] = str(cold_dir.resolve())
    env["FILE_KEYS_DIR"] = str(keys_dir.resolve())
    env["ORACLE_ARTIFACTS_DIR"] = str(oracle_dir.resolve())
    env["API_AUTH_SECRET"] = f"LiveE2E09C_Secret_{secrets.token_hex(24)}"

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

        _, admin_key, _, oracle_key, owner_key, buyer_key = _local_hardhat_keys()
        env["ORACLE_PRIVATE_KEY"] = oracle_key

        print("=== deploy:local ===")
        subprocess.run(
            _npm_cmd(["--prefix", "contracts", "run", "deploy:local"]),
            cwd=str(REPO_ROOT),
            env=env,
            check=True,
        )

        deployment_id = f"localhost-e2e09c-{secrets.token_hex(4)}"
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

        owner_addr_cs = Account.from_key(owner_key).address
        ext_ctx = load_deployment(
            manifest,
            REPO_ROOT,
            rpc_url="http://127.0.0.1:8545",
            load_env_signers=False,
            signer_keys={owner_addr_cs.lower(): owner_key},
        )
        reg_addr_lower = ext_ctx.image_registry.address.lower()
        raw_png = _make_demo_png()
        raw_sha256 = "0x" + hashlib.sha256(raw_png).hexdigest()

        with httpx.Client(timeout=30.0) as client:
            health = client.get(f"{base_url}/api/health").json()
            assert health["status"] == "healthy", health
            openapi = client.get(f"{base_url}/openapi.json").json()
            assert client.get(f"{base_url}/docs").status_code == 200

            # Prepare & register 1 real image by owner (so we have a real on-chain image_id=1 for ML/Cache/Oracle!)
            owner_addr, owner_tok, _ = _wallet_sign_in(client, base_url, owner_key)
            owner_hdr = {"Authorization": f"Bearer {owner_tok}"}
            prep = client.post(
                f"{base_url}/api/images/prepare",
                headers=owner_hdr,
                files={"file": ("e2e09c.png", raw_png, "image/png")},
                data={"title": "Lab 3 ML Cache Oracle Demo"},
            )
            assert prep.status_code == 201, prep.text
            pdata = prep.json()
            image_id, reg_tx = register_image_on_chain(
                ext_ctx,
                owner=owner_addr,
                cid=pdata["cid"],
                original_hash=bytes.fromhex(pdata["original_hash"].removeprefix("0x")),
            )
            conf = client.post(
                f"{base_url}/api/images/confirm",
                headers=owner_hdr,
                json={"upload_id": pdata["upload_id"], "tx_hash": reg_tx},
            )
            assert conf.status_code == 200, conf.text
            enc_size = int(pdata["encrypted_size_bytes"])

            # Map dataset_image_id=783 (hot image in VAL_SELECT 2026-10-05) for synthetic_demo mode
            with get_connection(db_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE images
                        SET dataset_image_id = 783
                        WHERE chain_id = 31337
                          AND deployment_id = %s
                          AND registry_address = %s
                          AND image_id = %s
                        """,
                        (deployment_id, reg_addr_lower, image_id),
                    )

            # Step 1: Regular user sign-in (buyer #5)
            buyer_addr, buyer_tok, buyer_v = _wallet_sign_in(client, base_url, buyer_key)
            buyer_hdr = {"Authorization": f"Bearer {buyer_tok}"}
            assert buyer_v["is_operator"] is False

            # Step 2: Regular user DENIED on operator operations (403)
            r_deny_ml = client.post(
                f"{base_url}/api/ml/predict",
                headers=buyer_hdr,
                json={"image_id": image_id, "mode": "synthetic_demo", "forecast_date": "2026-10-05"},
            )
            r_deny_plan = client.post(
                f"{base_url}/api/cache/plan/execute",
                headers=buyer_hdr,
                json={"mode": "synthetic_demo", "forecast_date": "2026-10-05"},
            )
            assert r_deny_ml.status_code == 403 and r_deny_plan.status_code == 403

            # Step 3: Operator sign-in (admin #1 with DEFAULT_ADMIN_ROLE)
            op_addr, op_tok, op_v = _wallet_sign_in(client, base_url, admin_key)
            op_hdr = {"Authorization": f"Bearer {op_tok}"}
            assert op_v["is_operator"] is True

            # Step 4: GET /api/ml/models (real 4-model comparison)
            models_resp = client.get(f"{base_url}/api/ml/models")
            assert models_resp.status_code == 200
            mdata = models_resp.json()
            assert len(mdata["models"]) == 4 and mdata["selected_config_id"] == "lgbm_11"

            # Step 5: POST /api/ml/predict for registered image #1
            pred_resp = client.post(
                f"{base_url}/api/ml/predict",
                headers=op_hdr,
                json={"image_id": image_id, "mode": "synthetic_demo", "forecast_date": "2026-10-05", "dataset_image_id": 783},
            )
            assert pred_resp.status_code == 200, pred_resp.text
            pred_data = pred_resp.json()
            forecast_id = pred_data["forecast_id"]

            # Step 6: GET /api/ml/predictions/{image_id} -> SHAP + 80% interval
            pred_det = client.get(f"{base_url}/api/ml/predictions/{image_id}", params={"mode": "synthetic_demo"}).json()
            assert pred_det["forecast_id"] == forecast_id
            assert len(pred_det["shap_contributions"]) == 5 and pred_det["shap_additivity_error"] < 1e-5

            # Step 7: Execute Cache Planner prefetch plan (reuses exact forecast_id!)
            plan_resp = client.post(
                f"{base_url}/api/cache/plan/execute",
                headers=op_hdr,
                json={
                    "mode": "synthetic_demo",
                    "forecast_date": "2026-10-05",
                    "explicit_prefetch_budget_bytes": enc_size * 2,
                },
            )
            assert plan_resp.status_code == 200, plan_resp.text
            plan_data = plan_resp.json()
            assert plan_data["fallback_mode"] is False and plan_data["actual_prefetch_bytes_cached"] == enc_size
            assert plan_data["items"][0]["forecast_id"] == forecast_id
            assert plan_data["items"][0]["in_ram_cache_after"] is True

            # Step 8: Verify actual RAM cache residency via GET /api/images/{image_id}
            img_det = client.get(f"{base_url}/api/images/{image_id}", headers=owner_hdr).json()
            assert img_det["in_ram_cache"] is True

            # Step 9: Authorized download served directly from RAM cache (X-Storage-Source: ram_cache)!
            dl_hit = client.get(f"{base_url}/api/images/{image_id}/content", headers=owner_hdr)
            assert dl_hit.status_code == 200
            assert dl_hit.headers["x-storage-source"] == "ram_cache"
            assert dl_hit.headers["x-original-sha256"] == raw_sha256
            assert dl_hit.content == raw_png

            # Step 10: Unauthorized buyer DENIED even on RAM cache hit (fail-closed 403)!
            dl_deny = client.get(f"{base_url}/api/images/{image_id}/content", headers=buyer_hdr)
            assert dl_deny.status_code == 403 and dl_deny.json()["code"] == "access_denied"

            # Step 11 & 12: Publish saved forecast_id to real CacheAuditRegistry via POST /api/oracle/publish
            pub_resp = client.post(
                f"{base_url}/api/oracle/publish",
                headers=op_hdr,
                json={
                    "image_id": image_id,
                    "existing_forecast_id": forecast_id,
                    "process_immediately": True,
                },
            )
            assert pub_resp.status_code == 200, pub_resp.text
            pub_data = pub_resp.json()
            assert pub_data["onchain_confirmed"] is True
            assert pub_data["job"]["status"] == "confirmed"
            assert pub_data["job"]["forecast_id"] == forecast_id
            audit_id = pub_data["job"]["audit_id"]
            assert int(audit_id) >= 1

            # Step 13: Fetch confirmed AuditRecord + verified IPFS report via GET /api/audit/reports/{audit_id}
            aud_resp = client.get(f"{base_url}/api/audit/reports/{audit_id}")
            assert aud_resp.status_code == 200, aud_resp.text
            aud_data = aud_resp.json()
            assert aud_data["verified"] is True and aud_data["audit"]["is_model_registered"] is True

            # Step 14: Independent integrity check via POST /api/audit/reports/{audit_id}/verify
            ver_resp = client.post(f"{base_url}/api/audit/reports/{audit_id}/verify")
            assert ver_resp.status_code == 200, ver_resp.text
            ver_data = ver_resp.json()
            assert ver_data["verified"] is True
            assert ver_data["onchain_report_hash"] == ver_data["computed_report_hash"]

            # Step 15: Repeat publish request is idempotent -> same audit_id, same tx_hash, no duplicate!
            pub_rep = client.post(
                f"{base_url}/api/oracle/publish",
                headers=op_hdr,
                json={"image_id": image_id, "existing_forecast_id": forecast_id},
            )
            assert pub_rep.status_code == 200
            rep_data = pub_rep.json()
            assert rep_data["reused_existing"] is True
            assert rep_data["job"]["audit_id"] == audit_id
            assert rep_data["job"]["tx_hash"] == pub_data["job"]["tx_hash"]

            jobs_list = client.get(f"{base_url}/api/oracle/jobs", headers=op_hdr).json()
            assert jobs_list["total_returned"] == 1 and jobs_list["items"][0]["status"] == "confirmed"

            # Step 16: Live operational telemetry via GET /api/cache/analytics
            analytics = client.get(f"{base_url}/api/cache/analytics").json()
            assert analytics["ram_cache"]["hits"] >= 1
            assert analytics["delivery_sources"]["ram_cache"]["requests"] == 1
            assert analytics["denied_user_requests"] == 1
            assert analytics["prefetch_requests"] == 1

            # Step 17: Verified offline simulation via GET /api/cache/simulation (JSON + CSV)
            sim_json = client.get(f"{base_url}/api/cache/simulation").json()
            sim_csv = client.get(f"{base_url}/api/cache/simulation", params={"format": "csv"})
            assert sim_csv.status_code == 200 and "lightgbm" in sim_csv.text
            sim_by_id = {s["strategy_id"]: s for s in sim_json["strategies"]}

        evidence = {
            "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "api_base_url": base_url,
            "swagger_ui_url": f"{base_url}/docs",
            "openapi_paths_count": len(openapi["paths"]),
            "openapi_paths": sorted(openapi["paths"].keys()),
            "deployment_id": deployment_id,
            "health_status": health["status"],
            "setup_image": {"image_id": image_id, "register_tx_hash": reg_tx, "cid": pdata["cid"]},
            "step_01_regular_user_auth": {"address": buyer_addr, "is_operator": buyer_v["is_operator"], "token": "<REDACTED>"},
            "step_02_operator_denied_for_user": {"ml_predict_status": r_deny_ml.status_code, "cache_plan_status": r_deny_plan.status_code},
            "step_03_operator_auth": {"address": op_addr, "roles": op_v["roles"], "is_operator": op_v["is_operator"], "token": "<REDACTED>"},
            "step_04_ml_models": {
                "model_count": len(mdata["models"]),
                "selected_config_id": mdata["selected_config_id"],
                "selected_model_sha256": mdata["selected_model_sha256"],
            },
            "step_05_06_forecast_and_shap": {
                "forecast_id": forecast_id,
                "predicted_count": pred_det["predicted_count"],
                "raw_prediction": pred_det["raw_prediction"],
                "interval": [pred_det["interval_low"], pred_det["interval_high"]],
                "nominal_coverage": pred_det["nominal_coverage"],
                "base_value": pred_det["base_value"],
                "shap_additivity_error": pred_det["shap_additivity_error"],
                "shap_features": [c["feature"] for c in pred_det["shap_contributions"]],
            },
            "step_07_08_cache_plan_and_residency": {
                "plan_id": plan_data["plan_id"],
                "fallback_mode": plan_data["fallback_mode"],
                "actual_prefetch_bytes_cached": plan_data["actual_prefetch_bytes_cached"],
                "in_ram_cache_after": img_det["in_ram_cache"],
            },
            "step_09_10_cache_hit_and_fail_closed_deny": {
                "authorized_status": dl_hit.status_code,
                "x_storage_source": dl_hit.headers["x-storage-source"],
                "unauthorized_status": dl_deny.status_code,
                "unauthorized_code": dl_deny.json()["code"],
            },
            "step_11_12_oracle_publish": {
                "status_code": pub_resp.status_code,
                "job_id": pub_data["job"]["job_id"],
                "forecast_id": pub_data["job"]["forecast_id"],
                "forecast_id_matches": pub_data["job"]["forecast_id"] == forecast_id,
                "audit_id": audit_id,
                "tx_hash": pub_data["job"]["tx_hash"],
                "report_uri": pub_data["job"]["report_uri"],
                "report_hash": pub_data["job"]["report_hash"],
                "onchain_confirmed": pub_data["onchain_confirmed"],
            },
            "step_13_14_audit_and_verify": {
                "audit_report_verified": aud_data["verified"],
                "is_model_registered": aud_data["audit"]["is_model_registered"],
                "verify_endpoint_verified": ver_data["verified"],
                "onchain_report_hash": ver_data["onchain_report_hash"],
                "computed_report_hash": ver_data["computed_report_hash"],
            },
            "step_15_idempotent_republish": {
                "reused_existing": rep_data["reused_existing"],
                "same_audit_id": rep_data["job"]["audit_id"] == audit_id,
                "same_tx_hash": rep_data["job"]["tx_hash"] == pub_data["job"]["tx_hash"],
                "total_jobs_in_scope": jobs_list["total_returned"],
            },
            "step_16_cache_analytics": {
                "ram_hits": analytics["ram_cache"]["hits"],
                "ram_used_bytes": analytics["ram_cache"]["used_bytes"],
                "ram_delivery_requests": analytics["delivery_sources"]["ram_cache"]["requests"],
                "denied_user_requests": analytics["denied_user_requests"],
                "prefetch_requests": analytics["prefetch_requests"],
            },
            "step_17_simulation": {
                "lru_hit_rate_pct": round(sim_by_id["lru"]["hit_rate"] * 100, 2),
                "lightgbm_hit_rate_pct": round(sim_by_id["lightgbm"]["hit_rate"] * 100, 2),
                "latency_improvement_pct": round(sim_by_id["lightgbm"]["latency_improvement_vs_lru_pct"], 2),
                "prefetch_ratio_pct": round(sim_by_id["lightgbm"]["prefetch_bytes_ratio"] * 100, 2),
                "capacity_violations": sim_by_id["lightgbm"]["capacity_violations"],
                "csv_status_code": sim_csv.status_code,
            },
        }

        out_path = REPO_ROOT / "runtime" / "api" / "lab3_09c_live_e2e_evidence.json"
        out_path.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        print("\n=== LAB3-09C Live 17-Step HTTP E2E Verification ===")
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
