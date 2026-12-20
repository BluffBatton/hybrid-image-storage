"""Defensive checks and cache invariants on isolated local fixtures."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
from web3.exceptions import ContractLogicError

from backend.blockchain_client import get_sale_terms
from backend.cache.ram_cache import CacheKey, RAMCache
from scripts.bootstrap_lab3 import checked_json, sign_in

from .chain import PRICE_WEI, submit
from .common import API, local_chain
from .workload import DATE, image_fixture, register_file


def safety(log, args):
    chain = local_chain()
    owner, oracle = (chain.accounts[role] for role in ("owner", "oracle"))
    accounts = chain.w3.eth.accounts[6:10]
    count = 1 if args.series == "pilot" else 4
    access = chain.access_payment.functions
    required_checks = []
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        owner_h = sign_in(client, chain, owner)
        operator_h = sign_in(client, chain, oracle)
        for index, buyer in enumerate(accounts[:count]):
            image, _ = register_file(client, chain, log, "E11", owner_h, image_fixture(args.seed+index, 32),
                                     f"Lab4-guard-{args.run_id}-{index}")
            buyer_h = sign_in(client, chain, buyer)
            path = f"/api/images/{image}/content"
            cases = []

            # A positive control warms the same ciphertext before the authorization checks.
            if client.get(path, headers=owner_h).status_code != 200:
                raise RuntimeError("The owner positive control failed")
            cases.append(("without_access", client.get(path, headers=buyer_h).status_code == 403))
            submit(chain, log, "E11", "grantAccess", access.grantAccess(image, buyer), owner, phase="setup")
            if client.get(path, headers=buyer_h).status_code != 200:
                raise RuntimeError("The grant positive control failed")
            submit(chain, log, "E11", "revokeAccess", access.revokeAccess(image, buyer), owner, phase="setup")
            cases.append(("revoked_access", client.get(path, headers=buyer_h).status_code == 403))
            sale_before = get_sale_terms(chain, image)
            denied = _denied(access.setSale(image, PRICE_WEI, True), buyer)
            cases.append(("foreign_sale_terms", denied and sale_before == get_sale_terms(chain, image)))

            owner_balance, buyer_balance = (access.balanceOf(a).call() for a in (owner, buyer))
            denied = _denied(access.withdraw(buyer_balance+1), buyer)
            cases.append(("withdrawal_isolation", denied and owner_balance == access.balanceOf(owner).call()
                          and buyer_balance == access.balanceOf(buyer).call()))
            audit_before = chain.cache_audit_registry.functions.totalAudits().call()
            payload = {"image_id": "1", "mode": "synthetic_demo", "forecast_date": DATE,
                       "should_cache": False, "decision_source": "operator_demo"}
            refusal = client.post("/api/oracle/publish", headers=buyer_h, json=payload)
            cases.append(("unprivileged_oracle", refusal.status_code == 403 and
                          audit_before == chain.cache_audit_registry.functions.totalAudits().call()))
            required_checks.extend(success for _, success in cases)
            for case, success in cases:
                log.add("E11", phase="nfr05", case=case, fixture=index, image_id=image,
                        negative_prevented=success, status="ok" if success else "error")
        bad = client.post("/api/ml/predict", headers=operator_h, json={
            "features": {"lag1": -1, "lag2": 1, "lag7": 1, "mean7": 1, "weekday": 9}})
        log.add("E11", phase="regression", case="invalid_forecast_features", http_status=bad.status_code,
                status="ok" if bad.status_code == 422 else "error")
        a = checked_json(client, "/api/oracle/publish", headers=operator_h, payload=payload)
        b = checked_json(client, "/api/oracle/publish", headers=operator_h, payload=payload)
        same = a["onchain_confirmed"] and a["job"]["audit_id"] == b["job"]["audit_id"] and b["reused_existing"]
        log.add("E11", phase="regression", case="idempotent_publication", audit_id=a["job"]["audit_id"],
                status="ok" if same else "error")
    if not all(required_checks) or not same or bad.status_code != 422:
        raise RuntimeError("A defensive acceptance check failed")


def _denied(call, actor):
    try:
        call.call({"from": actor})
    except ContractLogicError:
        return True
    return False


def capacity(log, args):
    cache = RAMCache(10_000)
    barrier = Barrier(4)
    loops = 2 if args.series == "pilot" else 20
    transitions = []

    def record(worker, step, action):
        state = cache.stats()
        transitions.append((worker, step, action, state))

    def worker(index):
        for step in range(loops):
            key = CacheKey(31337, "lab4-capacity", "0x" + "0"*39 + "1", index*100+step)
            barrier.wait(timeout=10)
            try:
                with cache.reservation_guard(key, 3_000) as outcome:
                    record(index, step, "reserve_"+outcome.status)
                    barrier.wait(timeout=10)
                    if outcome.reservation and (step+index) % 2:
                        cache.commit_reservation(outcome.reservation, b"x"*3_000)
                        record(index, step, "commit")
                record(index, step, "release")
            except Exception:
                barrier.abort()
                raise

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(worker, range(1, 5)))
    for index, step, action, state in transitions:
        log.add("E09", phase="capacity", worker=index, step=step, transition=action,
                capacity_bytes=state.capacity_bytes, used_bytes=state.used_bytes,
                reserved_bytes=state.reserved_bytes, max_total_bytes=state.max_total_bytes,
                violations=state.capacity_violations)
    stats = cache.stats()
    if stats.capacity_violations or stats.max_total_bytes > stats.capacity_bytes or stats.reserved_bytes:
        raise RuntimeError("RAM reservation invariant violated")

def fault_probe(log, args):
    import os
    from time import perf_counter_ns

    from backend.db import get_connection
    from backend.db.queries import requeue_paused_oracle_jobs
    from scripts.run_lab3_10d_fixture import map_image
    from .common import read_samples

    chain = local_chain()
    registry = chain.cache_audit_registry.functions
    if args.phase in {"pause", "resume"}:
        if args.fault != "oracle":
            raise ValueError("This toggle is only for the local Oracle registry")
        action = registry.pause if args.phase == "pause" else registry.unpause
        submit(chain, log, "E13", args.phase, action(), chain.accounts["pauser"], fault=args.fault)
        return
    root = log.directory.parent
    prefix = args.run_id.removesuffix("-" + args.phase)
    work = dict(fixtures={})
    with httpx.Client(base_url=API, timeout=20, trust_env=False) as client:
        health = client.get("/api/health")
        response = health.json()
        deployment = response["deployment_id"]
        component = "postgresql" if args.fault == "postgres" else args.fault
        component_status = response["components"][component]["status"]
        if args.phase == "before" and args.fault in {"ipfs", "oracle"}:
            owner = sign_in(client, chain, chain.accounts["owner"])
            image, expected = register_file(client, chain, log, "E13", owner, image_fixture(args.seed, 128),
                                            "Lab4-fault-"+args.run_id)
            work["fixtures"] = {"image": image, "digest": expected.hex()}
            if args.fault == "oracle":
                map_image(os.environ["DATABASE_URL"], deployment, chain.image_registry.address, image)
        elif args.phase != "before":
            before = read_samples(root/f"{prefix}-before")
            if before:
                work["fixtures"] = before[-1].get("fixtures", {})
        target = "/api/images" if args.fault == "postgres" else "/api/audit/reports/1"
        probe = client.get(target)
        during = args.phase == "during"
        verified = False
        ok = component_status != "healthy" and probe.status_code >= 400 if during else (
            response["status"] == "healthy" and probe.status_code == 200)
        audit_report, counts = {}, {}

        if args.fault == "ipfs" and during:
            import hashlib
            owner = sign_in(client, chain, chain.accounts["owner"])
            began = perf_counter_ns()
            cold = client.get(f"/api/images/{work['fixtures']['image']}/content", headers=owner)
            work["cold_http_ms"] = (perf_counter_ns()-began)/1e6
            work["cold_source"] = cold.headers.get("x-storage-source", "")
            ok &= (cold.status_code == 200 and work["cold_source"] == "cold_storage"
                   and hashlib.sha256(cold.content).hexdigest() == work["fixtures"]["digest"])

        if args.fault == "oracle" and args.phase != "before":
            operator = sign_in(client, chain, chain.accounts["oracle"])
            payload = {"image_id": str(work["fixtures"]["image"]), "mode": "synthetic_demo",
                       "forecast_date": DATE, "should_cache": False, "decision_source": "operator_demo",
                       "process_immediately": True}
            if during:
                probe = client.post("/api/oracle/publish", headers=operator, json=payload)
                body = probe.json()
                job = body.get("job", {})
                ok = component_status != "healthy" and probe.status_code == 202 and (
                    job.get("status") == "blocked_paused" and not body.get("onchain_confirmed") and body.get("job_created"))
                work["oracle_job"] = {"id": job.get("job_id"), "status": job.get("status"),
                                      "report_hash": job.get("report_hash")}
            else:
                earlier = read_samples(root/f"{prefix}-during")
                previous_job = next((r.get("oracle_job") for r in earlier if r.get("oracle_job")), None)
                if previous_job and previous_job["id"]:
                    if registry.paused().call():
                        raise RuntimeError("The audit registry is still paused")
                    with get_connection(os.environ["DATABASE_URL"]) as connection:
                        restarted = requeue_paused_oracle_jobs(connection, chain_id=31337, deployment_id=deployment,
                                                             audit_registry_address=chain.cache_audit_registry.address,
                                                             job_id=previous_job["id"])
                    if len(restarted) != 1:
                        raise RuntimeError("Expected the same blocked job to be requeued")
                    published = checked_json(client, "/api/oracle/publish", headers=operator, payload=payload)
                    result = published["job"]
                    ok &= (published["onchain_confirmed"] and result["job_id"] == previous_job["id"]
                           and result["report_hash"] == previous_job["report_hash"])
                    work["oracle_job"] = {"id": result["job_id"], "status": result["status"],
                                          "report_hash": result["report_hash"], "audit_id": result["audit_id"]}

        if not during:
            audit_report = checked_json(client, "/api/audit/reports/1/verify", payload={})
            verified = audit_report["verified"] and bool(audit_report["computed_report_hash"]) and (
                audit_report["computed_report_hash"] == audit_report["onchain_report_hash"])
            ok &= verified
            with get_connection(os.environ["DATABASE_URL"]) as connection:
                counts = connection.execute("SELECT (SELECT count(*) FROM images) AS images, "
                                            "(SELECT count(*) FROM oracle_jobs) AS oracle_jobs").fetchone()
        body = probe.json()
        log.add("E13", fault=args.fault, phase=args.phase, system_status=response["status"],
                component_status=component_status, http_status=probe.status_code,
                deployment_id=deployment, onchain_images=chain.image_registry.functions.totalImages().call(),
                onchain_audits=registry.totalAudits().call(), audit_verified=verified,
                audit_hash=audit_report.get("computed_report_hash"), database_counts=counts,
                error_message=body.get("detail", "") if isinstance(body.get("detail", ""), str) else "",
                status="ok" if ok else "error", **work)
        if not ok:
            raise RuntimeError("The fault response or recovery was inconsistent")
