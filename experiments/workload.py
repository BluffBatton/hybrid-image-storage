"""The Lab 3 HTTP flow and closed-loop workload on the isolated stack."""
import asyncio
import hashlib
import io
from datetime import date, timedelta
import os
import random
from time import perf_counter, perf_counter_ns

import httpx
from PIL import Image
from web3 import Web3

from backend.blockchain_client import get_image_record
from backend.db import get_connection
from scripts.bootstrap_lab3 import checked_json, sign_in
from scripts.run_lab3_10d_fixture import map_image

from .chain import PRICE_WEI, register, submit
from .common import API, CENTRAL, local_chain

DATE = "2026-10-05"


def image_fixture(seed, side=576):
    pixels = random.Random(seed).randbytes(side * side * 3)
    with io.BytesIO() as data:
        Image.frombytes("RGB", (side, side), pixels).save(data, format="PNG")
        return data.getvalue()


def register_file(client, chain, log, experiment, headers, data, title):
    with log.phase(experiment, "upload_prepare", byte_count=len(data)):
        payload = checked_json(client, "/api/images/prepare", headers=headers,
                               data={"title": title}, files={"file": ("sample.png", data, "image/png")})
    digest = hashlib.sha256(data).digest()
    if bytes.fromhex(payload["original_hash"].removeprefix("0x")) != digest:
        raise RuntimeError("Upload prepare digest mismatch")
    image, receipt = register(chain, log, experiment, payload["cid"], digest, phase="chain_register")
    with log.phase(experiment, "upload_confirm"):
        checked_json(client, "/api/images/confirm", headers=headers, payload={
            "upload_id": payload["upload_id"], "tx_hash": Web3.to_hex(receipt.transactionHash)})
    return image, digest


def checked_download(client, image, headers):
    result = client.get(f"/api/images/{image}/content", headers=headers)
    result.raise_for_status()
    return result


def flow(log, args):
    chain = local_chain()
    owner, buyer, operator = (chain.accounts[role] for role in ("owner", "buyer", "oracle"))
    data = image_fixture(args.seed)
    profile = args.flow_profile
    comparable = profile == "shared"
    access = chain.access_payment.functions
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        begin = perf_counter_ns()
        with log.phase("E05", "wallet_auth", operator_timed=True):
            owner_h, buyer_h, operator_h = (sign_in(client, chain, actor) for actor in (owner, buyer, operator))
        shared_start = perf_counter_ns()
        image, digest = register_file(client, chain, log, "E05", owner_h, data, "Lab4-flow-"+args.run_id)
        submit(chain, log, "E05", "setSale", access.setSale(image, PRICE_WEI, True), owner, phase="sale")
        deadline = chain.w3.eth.get_block("latest").timestamp + 3600
        submit(chain, log, "E05", "buyAccess", access.buyAccess(image, deadline), buyer, PRICE_WEI, phase="buy")
        if not comparable:
            with log.phase("E05", "access_check"):
                if not access.hasAccess(image, buyer).call():
                    raise RuntimeError("Buyer access was not confirmed")
        if profile == "hot":
            with log.phase("E05", "prime_download"):
                checked_download(client, image, buyer_h)
        with log.phase("E05", "full_download"):
            response = checked_download(client, image, buyer_h)
        source = response.headers.get("x-storage-source", "")
        expected_source = "ram_cache" if profile == "hot" else "ipfs"
        if source != expected_source:
            raise RuntimeError("The initial delivery does not match the preassigned profile")
        # E10 verifies the same returned digest against the registration fixture in both systems.
        with log.phase("E05", "sha256", storage_source=source, byte_count=len(response.content)):
            onchain = (bytes.fromhex(response.headers["x-original-sha256"].removeprefix("0x")) if comparable
                       else bytes(get_image_record(chain, image)["original_hash"]))
            if hashlib.sha256(response.content).digest() != onchain or onchain != digest:
                raise RuntimeError("Download digest mismatch")
        fixture_start = perf_counter_ns()
        health = checked_json(client, "/api/health")
        # Assign synthetic-demo history to the fixture through the original Lab 3 helper.
        with log.phase("E05", "fixture_mapping", included_in_comparison=False):
            map_image(os.environ["DATABASE_URL"], health["deployment_id"], chain.image_registry.address, image)
        fixture_milliseconds = (perf_counter_ns()-fixture_start)/1e6
        parameters = {"mode": "synthetic_demo", "forecast_date": DATE}
        if not comparable:
            with log.phase("E05", "ml_inference"):
                forecast = checked_json(client, "/api/ml/predict", headers=operator_h,
                                        payload={**parameters, "image_id": str(image), "dataset_image_id": 783})
            with log.phase("E05", "cache_planner"):
                plan = checked_json(client, "/api/cache/plan/execute", headers=operator_h, payload={
                    **parameters, "explicit_prefetch_budget_bytes": 4 * (len(data)+33)})
                if plan["fallback_mode"]:
                    raise RuntimeError("Cache Planner unexpectedly fell back")
        if comparable:
            # The Oracle's standalone public path predicts and publishes in one call, like SQL audit.
            audit_request = {**parameters, "image_id": str(image), "dataset_image_id": 783,
                             "should_cache": False, "decision_source": "operator_demo", "process_immediately": True}
        else:
            audit_request = {"image_id": str(image), "existing_forecast_id": forecast["forecast_id"],
                             "process_immediately": True}
        with log.phase("E05", "ml_and_oracle" if comparable else "oracle_publication"):
            published = checked_json(client, "/api/oracle/publish", headers=operator_h, payload=audit_request)
            if not published["onchain_confirmed"]:
                raise RuntimeError("Oracle did not confirm")
        audit_job = published["job"]
        audit = audit_job["audit_id"]
        receipt = chain.w3.eth.get_transaction_receipt(audit_job["tx_hash"])
        if receipt.status != 1:
            raise RuntimeError("Oracle receipt verification failed")
        log.add("E05", phase="oracle_receipt", operation="publishAudit", tx_hash=audit_job["tx_hash"],
                block=receipt.blockNumber, gas_used=receipt.gasUsed)
        with log.phase("E05", "audit_verification"):
            verified = checked_json(client, f"/api/audit/reports/{audit}/verify", payload={})
            if not verified["verified"]:
                raise RuntimeError("Oracle audit hash mismatch")
        if not comparable:
            log.add("E05", phase="total", elapsed_ms=(perf_counter_ns()-begin)/1e6,
                    architecture="evm", image_id=image, file_sha256=digest.hex(), audit_id=audit,
                    user_think_time_included=False, flow_profile=profile)
        submit(chain, log, "E05", "revokeAccess", access.revokeAccess(image, buyer), owner, phase="revoke")
        with log.phase("E05", "revoked_download"):
            denied = client.get(f"/api/images/{image}/content", headers=buyer_h)
            if denied.status_code != 403:
                raise RuntimeError("Revoked access should be denied")
        if comparable:
            log.add("E10", phase="total", architecture="evm", file_sha256=digest.hex(),
                    elapsed_ms=(perf_counter_ns()-shared_start)/1e6-fixture_milliseconds,
                    fixture_excluded_ms=fixture_milliseconds, flow_profile=profile,
                    image_id=image, audit_id=audit, revoked_http_status=denied.status_code)
        submit(chain, log, "E05", "withdraw", access.withdraw(PRICE_WEI), owner, phase="withdraw")


def load(log, args):
    chain = local_chain()
    if args.series == "pilot" and (args.clients > 20 or args.seconds > 5 or args.minimum > 60):
        raise ValueError("Keep the load pilot short")
    if args.mode == "ram" and args.series != "pilot" and args.clients == 20 and args.minimum < 1000:
        raise ValueError("NFR-01 requires at least 1,000 successful RAM responses")
    size_limit = 1024 * 1024
    accounts = chain.w3.eth.accounts[6:6+args.clients]
    if len(accounts) != args.clients:
        raise RuntimeError("Insufficient independent local test accounts")
    owner, operator = (chain.accounts[role] for role in ("owner", "oracle"))
    data = image_fixture(args.seed)
    if len(data) > size_limit:
        raise RuntimeError("NFR-01 fixture exceeds 1 MiB")
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        owner_h = sign_in(client, chain, owner)
        image, digest = register_file(client, chain, log, "E04", owner_h, data, "Lab4-load-"+args.run_id)
        for account in accounts:
            submit(chain, log, "E04", "grantAccess", chain.access_payment.functions.grantAccess(image, account),
                   owner, phase="fixture_grant")
        headers = [sign_in(client, chain, account) for account in accounts]
        operator_h = sign_in(client, chain, operator)
        oracle_jobs = []
        if args.mode == "mixed":
            deployment = checked_json(client, "/api/health")["deployment_id"]
            for index in range(args.oracle_fixtures):
                item, _ = register_file(client, chain, log, "E04", owner_h, image_fixture(args.seed+index, 32),
                                        f"Lab4-oracle-{args.run_id}-{index}")
                map_image(os.environ["DATABASE_URL"], deployment, chain.image_registry.address, item)
                for offset in range(7):
                    day = date.fromisoformat(DATE) + timedelta(days=offset)
                    oracle_jobs.append({"image_id": str(item), "mode": "synthetic_demo",
                                        "forecast_date": day.isoformat(), "should_cache": False,
                                        "decision_source": "operator_demo"})
        checked_download(client, image, owner_h)
        if checked_download(client, image, owner_h).headers.get("x-storage-source") != "ram_cache":
            raise RuntimeError("RAM fixture could not be warmed")
    log.save("fixture.json", dict(image_id=image, byte_count=len(data), sha256=digest.hex(),
                                 warmup_seconds=args.warmup, min_duration_seconds=args.seconds,
                                 minimum_successes=args.minimum, clients=args.clients, mode=args.mode,
                                 oracle_unique_jobs=len(oracle_jobs), mix={"download": 75, "metadata": 20, "forecast": 4, "oracle": 1}
                                 if args.mode == "mixed" else {"download": 100}))
    asyncio.run(_requests(log, args, image, len(data), headers, operator_h, oracle_jobs=oracle_jobs))


async def _requests(log, args, image, file_size, sessions, operator, centralized=False, oracle_jobs=()):
    limits = httpx.Limits(max_connections=args.clients, max_keepalive_connections=args.clients)
    base_url = CENTRAL if centralized else API
    content_path = f"/images/{image}/content" if centralized else f"/api/images/{image}/content"
    architecture = "centralized" if centralized else "evm"
    async with httpx.AsyncClient(base_url=base_url, timeout=12, limits=limits, trust_env=False) as client:
        rngs = [random.Random(args.seed + 1009*i) for i in range(len(sessions))]
        operations = ("download", "metadata", "forecast", "oracle")
        job_pool = iter(oracle_jobs)

        async def sample(vu, phase):
            use_mix = args.mode == "mixed"
            action = rngs[vu].choices(operations, (75, 20, 4, 1))[0] if use_mix else "download"
            request = {
                "download": ("GET", content_path, sessions[vu], None),
                "metadata": ("GET", f"/api/images/{image}", sessions[vu], None),
                "forecast": ("POST", "/api/ml/predict", operator, {"image_id": "1", "mode": "synthetic_demo",
                                                                  "forecast_date": DATE, "dataset_image_id": 783}),
                "oracle": ("POST", "/api/oracle/publish", operator, {"image_id": "1", "mode": "synthetic_demo",
                                                                     "forecast_date": DATE, "should_cache": False,
                                                                     "decision_source": "operator_demo"}),
            }[action]
            oracle_is_unique = False
            if action == "oracle" and phase == "measurement":
                job = next(job_pool, None)
                if job is not None:
                    request = (request[0], request[1], request[2], job)
                    oracle_is_unique = True
            start = perf_counter_ns()
            code, byte_count, source, error = None, 0, "", ""
            try:
                reply = await client.request(request[0], request[1], headers=request[2], json=request[3])
                code, byte_count = reply.status_code, len(reply.content)
                source = reply.headers.get("x-storage-source", "")
                if not reply.is_success:
                    error = "http_error"
                elif action == "download" and (byte_count != file_size or not source):
                    error = "unexpected_payload"
                elif action == "download" and args.mode == "ram" and source != "ram_cache":
                    error = "ram_miss"
            except httpx.HTTPError as exc:
                error = type(exc).__name__
            elapsed = (perf_counter_ns()-start)/1e6
            log.add("E04", phase=phase, architecture=architecture, clients=len(sessions), operation=action, vu=vu, elapsed_ms=elapsed,
                    http_status=code, byte_count=byte_count, storage_source=source,
                    oracle_unique_requested=oracle_is_unique if action == "oracle" else None,
                    status="error" if error else "ok", error_kind=error)
            return not error

        if args.warmup:
            cutoff = perf_counter() + args.warmup

            async def warm(vu):
                while perf_counter() < cutoff:
                    await sample(vu, "warmup")

            await asyncio.gather(*(warm(vu) for vu in range(len(sessions))))
        started = perf_counter()
        successes = 0

        async def virtual_user(vu):
            nonlocal successes
            while perf_counter() - started < args.seconds or successes < args.minimum:
                if perf_counter() - started > max(30, 3 * args.seconds):
                    break
                accepted = await sample(vu, "measurement")
                successes += int(accepted)

        await asyncio.gather(*(virtual_user(vu) for vu in range(len(sessions))))
        log.save("window.json", {"seconds": perf_counter()-started, "successes": successes})
        if successes < args.minimum:
            raise RuntimeError("Minimum successful responses were not collected")


def integrity(log, args):
    chain = local_chain()
    count = 2 if args.series == "pilot" else 20
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        headers = sign_in(client, chain, chain.accounts["owner"])
        for index in range(count):
            data = image_fixture(args.seed+20*(args.repeat-1)+index, side=32)
            image, expected = register_file(client, chain, log, "E12", headers, data,
                                            f"Lab4-integrity-{args.run_id}-{index}")
            delivered = checked_download(client, image, headers).content
            registered = bytes(get_image_record(chain, image)["original_hash"])
            if delivered != data or expected != registered:
                raise RuntimeError("Integrity positive fixture is inconsistent")
            with Image.open(io.BytesIO(delivered)) as image_copy, io.BytesIO() as altered:
                red, green, blue = image_copy.getpixel((0, 0))
                image_copy.putpixel((0, 0), (red ^ 1, green, blue))
                image_copy.save(altered, format="PNG")
                different_valid_copy = altered.getvalue()
            for variant, payload in (("original", delivered), ("changed", different_valid_copy)):
                computed = hashlib.sha256(payload).digest()
                check = "MATCH" if computed == registered else "MISMATCH"
                correct = (check == "MATCH") == (variant == "original")
                log.add("E12", phase="independent_hash", image_id=image, variant=variant, outcome=check,
                        byte_count=len(payload), onchain_sha256=registered.hex(), computed_sha256=computed.hex(),
                        status="ok" if correct else "error")
                if not correct:
                    raise RuntimeError("Unexpected hash-check result")


def storage_paths(log, args):
    chain = local_chain()
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        headers = sign_in(client, chain, chain.accounts["owner"])
        sides = (64, 208, 576) if args.series == "measurement" else (208,)
        for side in sides:
            data = image_fixture(args.seed+side, side)
            image, expected = register_file(client, chain, log, "E09", headers, data, f"Lab4-path-{args.run_id}-{side}")
            for intended in ("ipfs", "ram_cache"):
                started = perf_counter_ns()
                response = checked_download(client, image, headers)
                elapsed = (perf_counter_ns()-started)/1e6
                source = response.headers["x-storage-source"]
                correct = hashlib.sha256(response.content).digest() == expected and source == intended
                log.add("E09", phase="live_source", elapsed_ms=elapsed, storage_source=source,
                        byte_count=len(response.content), expected_source=intended,
                        latency_kind="measured_http", status="ok" if correct else "error")
                if not correct:
                    raise RuntimeError("The live source measurement differed from its control")

def live_cache(log, args):
    """Small paired control of the actual API cache and planner."""
    chain = local_chain()
    day = str(date.fromisoformat(DATE) + timedelta(days=(args.repeat-1) % 7))
    with httpx.Client(base_url=API, timeout=30, trust_env=False) as client:
        owner = sign_in(client, chain, chain.accounts["owner"])
        operator = sign_in(client, chain, chain.accounts["oracle"])
        deployment = checked_json(client, "/api/health")["deployment_id"]
        fixtures = []
        for index in range(4):
            png = image_fixture(args.seed+index, 96)
            image, expected = register_file(client, chain, log, "E09", owner, png,
                                            f"Lab4-replay-{args.run_id}-{index}")
            map_image(os.environ["DATABASE_URL"], deployment, chain.image_registry.address, image)
            fixtures.append((image, expected, len(png)))
            checked_json(client, "/api/ml/predict", headers=operator, payload={
                "image_id": str(image), "mode": "synthetic_demo", "forecast_date": day, "dataset_image_id": 783})
        # The same request order and PNG hashes are used in each arm.
        rng = random.Random(args.seed)
        order = list(range(4)) + rng.choices(range(4), weights=(4, 3, 2, 1), k=16)
        issued_bytes = sum(fixtures[i][2] for i in order)
        strategies = ("lru", "lightgbm") if args.repeat % 2 else ("lightgbm", "lru")
        log.save("live_fixture.json", {"sequence": order, "fixture_sha256": [digest.hex() for _, digest, _ in fixtures],
                                       "issued_bytes": issued_bytes, "forecast_date": day,
                                       "order": strategies, "profile": "paired_http_control"})
        for strategy in strategies:
            client.delete("/api/cache/clear", headers=operator).raise_for_status()
            if strategy == "lightgbm":
                plan = checked_json(client, "/api/cache/plan/execute", headers=operator, payload={
                    "mode": "synthetic_demo", "forecast_date": day,
                    "explicit_prefetch_budget_bytes": int(0.20*issued_bytes)})
                log.add("E09", phase="live_plan", strategy_id=strategy,
                        prefetch_transferred_bytes=plan["actual_prefetch_bytes_transferred"],
                        prefetch_cached_bytes=plan["actual_prefetch_bytes_cached"],
                        fallback=plan["fallback_mode"])
                if plan["fallback_mode"]:
                    raise RuntimeError("The live planner did not use the frozen model")
            for i, index in enumerate(order):
                image, expected, size = fixtures[index]
                started = perf_counter_ns()
                response = checked_download(client, image, owner)
                elapsed = (perf_counter_ns()-started)/1e6
                correct = hashlib.sha256(response.content).digest() == expected
                log.add("E09", phase="live_pair", latency_kind="measured_http", strategy_id=strategy,
                        request_index=i, byte_count=size, storage_source=response.headers["x-storage-source"],
                        elapsed_ms=elapsed, status="ok" if correct else "error")
                if not correct:
                    raise RuntimeError("Live replay file did not match its catalog hash")
