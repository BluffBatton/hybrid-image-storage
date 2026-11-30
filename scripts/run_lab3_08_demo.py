"""Reproducible CLI integration demonstration for LAB3-08 (RAM Cache + Cache Planner + Oracle).

Executes the full 9-step demonstration on a dedicated local Hardhat + IPFS Kubo + PostgreSQL 18 stand:
1. Registers encrypted synthetic image #1 on-chain (NO user download warmup!).
2. Runs Cache Planner with verified frozen LightGBM lgbm_11 (decision_source='cache_planner').
3. Saves the plan in PostgreSQL (cache_plans + ml_forecasts.should_cache=True).
4. Prefetches encrypted image #1 into RAMCache (logged as request_type='prefetch').
5. First authorized user download gets a direct RAM cache hit (source='ram_cache').
6. Verifies decrypted original SHA-256 against ImageRegistry.originalHash.
7. Verifies unauthorized user is denied fail-closed EVEN ON RAM cache hit.
8. Publishes the exact planner decision via OracleService (decision_source='cache_planner',
   reusing the exact ml_forecasts row without duplicate forecasts).
9. Verifies on-chain audit_id, isModelRegistered=True, and IPFS report integrity.

Safety: fails closed if an external local IPFS/Hardhat service is already running unless
--allow-existing-services is explicitly passed; reads ORACLE_PRIVATE_KEY from env only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.run_lab3_07_live_suite import (
    _is_hardhat_up,
    _is_http_up,
    _load_env_if_present,
    _npm_cmd,
    _npx_cmd,
    _resolve_ipfs_binary,
    _run_step,
    _terminate_owned_proc,
    _wait_until,
    check_external_services_guard,
)


def _run_inprocess_demo(repo_root: Path, env: dict[str, str], evidence_path: Path) -> dict:
    from backend.blockchain_client import (
        buy_access,
        check_access,
        get_active_oracle,
        get_audit_record,
        get_image_record,
        get_manifest_path,
        get_sale_terms,
        load_deployment,
    )
    from backend.cache import (
        CacheKey,
        RAMCache,
        publish_planner_decision_via_oracle,
        retrieve_image_with_cache,
        run_cache_plan_and_prefetch,
    )
    from backend.crypto_storage import HEADER_AAD, MIN_ENCRYPTED_SIZE, save_cold_copy
    from backend.db import (
        get_connection,
        get_image,
        init_schema,
        insert_image,
        list_ml_forecasts,
        resolve_database_url,
    )
    from backend.image_flow import AccessDeniedError
    from backend.ipfs_client import DEFAULT_IPFS_API_URL, ipfs_cat
    from oracle.preparation import load_verified_oracle_forecaster
    from oracle.reports import verify_offchain_report_against_audit
    from oracle.service import (
        OracleService,
        _is_model_registered,
        _resolve_scoped_cold_dir,
        derive_deployment_id_from_manifest,
        resolve_oracle_private_key,
    )

    manifest_path = get_manifest_path(repo_root, "localhost")
    ctx = load_deployment(manifest_path, repo_root, load_env_signers=False)
    deployment_id = derive_deployment_id_from_manifest(manifest_path)
    oracle_addr = get_active_oracle(ctx)
    oracle_pk = resolve_oracle_private_key(
        expected_oracle_address=oracle_addr, chain_id=ctx.chain_id, env=env
    )
    db_url = resolve_database_url(env.get("DATABASE_URL"))
    init_schema(db_url)
    forecaster = load_verified_oracle_forecaster()

    image_id = 1
    buyer_addr = ctx.accounts["buyer"]
    unauth_addr = "0x976EA74026E726554dB657fA54763abd0C3a0aa9"
    if not check_access(ctx, image_id, buyer_addr):
        price_wei, sale_enabled = get_sale_terms(ctx, image_id)
        assert sale_enabled and price_wei > 0
        latest_ts = int(ctx.w3.eth.get_block("latest")["timestamp"])
        buy_access(ctx, buyer=buyer_addr, image_id=image_id, price_wei=price_wei, deadline=latest_ts + 3600)

    onchain_img = get_image_record(ctx, image_id)
    enc_bytes = ipfs_cat(onchain_img["cid"], api_url=DEFAULT_IPFS_API_URL)
    assert len(enc_bytes) > MIN_ENCRYPTED_SIZE and enc_bytes.startswith(HEADER_AAD)
    encrypted_size_bytes = len(enc_bytes)
    plaintext_size_bytes = encrypted_size_bytes - MIN_ENCRYPTED_SIZE

    cold_root = Path(env.get("COLD_STORAGE_DIR", str(repo_root / "runtime" / "cold")))
    scoped_cold_dir = _resolve_scoped_cold_dir(
        cold_root, chain_id=ctx.chain_id, deployment_id=deployment_id
    )
    saved_cold = save_cold_copy(scoped_cold_dir, onchain_img["cid"], enc_bytes)
    cold_rel = saved_cold.resolve().relative_to(repo_root.resolve()).as_posix()
    keys_dir = Path(env.get("FILE_KEYS_DIR", str(repo_root / "runtime" / "keys")))

    with get_connection(db_url) as conn:
        if (
            get_image(
                conn,
                chain_id=ctx.chain_id,
                deployment_id=deployment_id,
                registry_address=ctx.image_registry.address,
                image_id=image_id,
            )
            is None
        ):
            insert_image(
                conn,
                chain_id=ctx.chain_id,
                deployment_id=deployment_id,
                registry_address=ctx.image_registry.address,
                image_id=image_id,
                owner_address=onchain_img["owner"],
                title=f"LAB3-08 Demo Image #{image_id}",
                mime_type="image/png",
                size_bytes=plaintext_size_bytes,
                encrypted_size_bytes=encrypted_size_bytes,
                cid=onchain_img["cid"],
                original_hash=onchain_img["original_hash"].hex(),
                cold_path=cold_rel,
                dataset_image_id=783,
                registered_at=datetime.fromtimestamp(onchain_img["registered_at"], tz=timezone.utc),
            )

    # Fresh empty RAMCache (strictly NO prior user download warmup!).
    cache = RAMCache(capacity_bytes=encrypted_size_bytes * 10)
    key = CacheKey(
        chain_id=ctx.chain_id,
        deployment_id=deployment_id,
        registry_address=ctx.image_registry.address,
        image_id=image_id,
    )
    assert cache.contains(key) is False

    # Run Cache Planner (LightGBM lgbm_11) -> persist plan -> verified AES-GCM+SHA-256 prefetch into RAMCache!
    plan_res = run_cache_plan_and_prefetch(
        database_url=db_url,
        cache=cache,
        chain_id=ctx.chain_id,
        deployment_id=deployment_id,
        registry_address=ctx.image_registry.address,
        forecast_date=date(2026, 10, 5),
        mode="synthetic_demo",
        ipfs_cat_fn=lambda c: ipfs_cat(c, api_url=DEFAULT_IPFS_API_URL),
        cold_dir=scoped_cold_dir,
        keys_dir=keys_dir,
        forecaster=forecaster,
        explicit_prefetch_budget_bytes=encrypted_size_bytes * 2,
    )
    assert plan_res.fallback_mode is False
    assert plan_res.actual_prefetch_bytes_cached == encrypted_size_bytes
    assert cache.contains(key) is True
    planner_dec = next(d for d in plan_res.decisions if d.image_id == image_id)

    # First authorized user request -> guaranteed RAM cache hit (IPFS hook intentionally raises if called!).
    def forbid_ipfs(_cid: str) -> bytes:
        raise AssertionError("IPFS must not be called on prefetched RAM cache hit!")

    retrieval = retrieve_image_with_cache(
        cache=cache,
        cache_key=key,
        user_address=buyer_addr,
        cold_dir=scoped_cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda i, u: check_access(ctx, i, u),
        get_record_fn=lambda i: get_image_record(ctx, i),
        ipfs_cat_fn=forbid_ipfs,
        expected_encrypted_size=encrypted_size_bytes,
    )
    assert retrieval.source == "ram_cache"
    assert retrieval.computed_hash_hex == "0x" + onchain_img["original_hash"].hex()

    # Unauthorized user request -> denied fail-closed EVEN ON RAM cache hit!
    denied_ok = False
    try:
        retrieve_image_with_cache(
            cache=cache,
            cache_key=key,
            user_address=unauth_addr,
            cold_dir=scoped_cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda i, u: check_access(ctx, i, u),
            get_record_fn=lambda i: get_image_record(ctx, i),
            ipfs_cat_fn=forbid_ipfs,
        )
    except AccessDeniedError:
        denied_ok = True
    assert denied_ok is True

    # Publish planner decision via OracleService (decision_source='cache_planner', exact forecast_id!).
    oracle_svc = OracleService(
        database_url=db_url,
        deployment_ctx=ctx,
        deployment_id=deployment_id,
        oracle_address=oracle_addr,
        oracle_private_key=oracle_pk,
        forecaster=forecaster,
        ipfs_api_url=DEFAULT_IPFS_API_URL,
    )
    prepared, proc_res = publish_planner_decision_via_oracle(
        oracle_service=oracle_svc,
        plan_result=plan_res,
        image_id=image_id,
    )
    assert proc_res.status == "confirmed" and proc_res.audit_id is not None
    assert int(prepared.job["forecast_id"]) == planner_dec.forecast_id

    onchain_audit = get_audit_record(ctx, proc_res.audit_id)
    ipfs_rep_bytes = ipfs_cat(str(proc_res.report_uri).removeprefix("ipfs://"), api_url=DEFAULT_IPFS_API_URL)
    ipfs_rep = json.loads(ipfs_rep_bytes.decode("utf-8"))
    ver = verify_offchain_report_against_audit(
        report_bytes=ipfs_rep_bytes,
        input_bytes=prepared.input_bytes,
        onchain_audit=onchain_audit,
        expected_oracle_address=oracle_addr,
        expected_report_uri=proc_res.report_uri,
    )
    model_registered = _is_model_registered(ctx, forecaster.model_version_bytes32)
    rcpt = ctx.w3.eth.get_transaction_receipt(str(proc_res.tx_hash))

    with get_connection(db_url) as conn:
        fc_rows = list_ml_forecasts(
            conn,
            chain_id=ctx.chain_id,
            deployment_id=deployment_id,
            registry_address=ctx.image_registry.address,
        )

    evidence = {
        "deployment_id": deployment_id,
        "chain_id": ctx.chain_id,
        "image_id": image_id,
        "catalog_sizes": {
            "plaintext_size_bytes": plaintext_size_bytes,
            "encrypted_size_bytes": encrypted_size_bytes,
            "cold_path": cold_rel,
            "cid": onchain_img["cid"],
        },
        "cache_plan": {
            "plan_id": plan_res.plan_row["plan_id"],
            "status": plan_res.plan_row["status"],
            "mode": plan_res.mode,
            "model_sha256": plan_res.model_sha256,
            "planned_prefetch_budget_bytes": plan_res.planned_prefetch_budget_bytes,
            "actual_prefetch_bytes_cached": plan_res.actual_prefetch_bytes_cached,
            "forecast_id": planner_dec.forecast_id,
            "predicted_count": planner_dec.predicted_count,
            "should_cache": planner_dec.should_cache,
            "ram_cache_stats_after_user_hit": cache.stats().to_dict(),
        },
        "first_user_request": {
            "requester": buyer_addr,
            "source": retrieval.source,
            "original_sha256_verified": retrieval.computed_hash_hex == retrieval.expected_hash_hex,
            "original_sha256": retrieval.computed_hash_hex,
            "encrypted_size_bytes": retrieval.encrypted_size_bytes,
        },
        "unauthorized_user_request": {
            "requester": unauth_addr,
            "denied_fail_closed_on_cache_hit": denied_ok,
        },
        "oracle_publication": {
            "job_id": prepared.job["job_id"],
            "forecast_id": prepared.job["forecast_id"],
            "forecasts_in_scope_count": len(fc_rows),
            "decision_source": ipfs_rep["cachingDecision"]["decisionSource"],
            "should_cache": ipfs_rep["cachingDecision"]["shouldCache"],
            "audit_id": proc_res.audit_id,
            "tx_hash": proc_res.tx_hash,
            "block_number": int(rcpt["blockNumber"]),
            "gas_used": int(rcpt["gasUsed"]),
            "ipfs_report_uri": proc_res.report_uri,
            "is_model_registered": model_registered,
            "integrity_verification": ver,
        },
    }
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return evidence


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reproducible LAB3-08 live integration CLI demo & full test suite.")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument(
        "--evidence-out",
        type=Path,
        default=None,
        help="Output JSON path (default: runtime/cache-sim/lab3_08_live_demo_evidence.json)",
    )
    parser.add_argument("--allow-existing-services", action="store_true")
    parser.add_argument("--run-tests", action="store_true", help="Also run cache, oracle, DB, and Lab 2 test suites")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    python_exe = sys.executable
    evidence_path = (
        args.evidence_out.resolve()
        if args.evidence_out is not None
        else (repo_root / "runtime" / "cache-sim" / "lab3_08_live_demo_evidence.json")
    )

    env = os.environ.copy()
    _load_env_if_present(repo_root / "runtime" / "pg_local.env", env)
    _load_env_if_present(repo_root / ".env", env)
    env.setdefault("IPFS_PATH", str(repo_root / "runtime" / "ipfs"))
    if not env.get("ORACLE_PRIVATE_KEY"):
        raise RuntimeError("ORACLE_PRIVATE_KEY must be provided via environment or local .env.")

    ipfs_up = _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True)
    hh_up = _is_hardhat_up("http://127.0.0.1:8545")
    check_external_services_guard(
        ipfs_running=ipfs_up,
        hardhat_running=hh_up,
        allow_existing_services=bool(args.allow_existing_services),
    )

    ipfs_proc: subprocess.Popen | None = None
    hh_proc: subprocess.Popen | None = None
    try:
        if not ipfs_up:
            ipfs_proc = subprocess.Popen(
                [_resolve_ipfs_binary(repo_root), "daemon"],
                cwd=str(repo_root),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _wait_until(lambda: _is_http_up("http://127.0.0.1:5001/api/v0/version", post=True), "IPFS Kubo")
        if not hh_up:
            hh_proc = subprocess.Popen(
                _npx_cmd(["hardhat", "node", "--hostname", "127.0.0.1", "--port", "8545"]),
                cwd=str(repo_root / "contracts"),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _wait_until(lambda: _is_hardhat_up("http://127.0.0.1:8545"), "Hardhat Network")

        _run_step(_npm_cmd(["run", "deploy:local"]), cwd=repo_root / "contracts", env=env, label="deploy:local")
        _run_step(
            [python_exe, str(Path("scripts") / "seed_demo.py"), "--network", "localhost", "--force"],
            cwd=repo_root,
            env=env,
            label="seed_demo",
        )

        print("=== LAB3-08 Live Cache Prefetch + Cache Hit + Oracle Demo ===", flush=True)
        evidence = _run_inprocess_demo(repo_root, env, evidence_path)
        print(json.dumps(evidence, indent=2, ensure_ascii=False), flush=True)
        print(f"Saved LAB3-08 live demo evidence to {evidence_path}", flush=True)

        if args.run_tests:
            _run_step(
                [python_exe, "-m", "pytest", "backend/tests/test_ram_cache.py", "backend/tests/test_cache_concurrency.py", "-v"],
                cwd=repo_root,
                env=env,
                label="pytest LAB3-08 Cache & Concurrency tests",
            )
            _run_step(
                [python_exe, "-m", "pytest", "oracle/tests/test_oracle_service.py", "-v"],
                cwd=repo_root,
                env=env,
                label="pytest 14 Oracle Service tests",
            )
            _run_step(
                [python_exe, "-m", "pytest", "backend/tests/test_db_layer.py", "-v"],
                cwd=repo_root,
                env=env,
                label="pytest 16 PostgreSQL DB tests",
            )
            _run_step(
                [
                    python_exe,
                    "-m",
                    "pytest",
                    "backend/tests/test_storage_unit.py",
                    "backend/tests/test_deployment_and_signing.py",
                    "backend/tests/test_storage_integration.py",
                    "backend/tests/test_e2e_integration.py",
                    "oracle/tests/test_mock_oracle.py",
                    "-v",
                ],
                cwd=repo_root,
                env=env,
                label="pytest 32 Lab 2 tests",
            )
        return 0
    finally:
        _terminate_owned_proc(hh_proc)
        _terminate_owned_proc(ipfs_proc)


if __name__ == "__main__":
    raise SystemExit(main())
