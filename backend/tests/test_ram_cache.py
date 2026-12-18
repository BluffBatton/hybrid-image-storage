"""Unit, PostgreSQL, Simulator, and Live Integration tests for RAM Cache & Cache Planner (LAB3-08)."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from backend.blockchain_client import (
    LOCAL_CHAIN_ID,
    buy_access,
    check_access,
    get_active_oracle,
    get_audit_record,
    get_manifest_path,
    load_deployment,
    load_env_file,
    register_image_on_chain,
    set_sale,
)
from backend.cache import (
    CacheKey,
    CachePlannerError,
    CandidateScore,
    InvalidReservationError,
    RAMCache,
    SimulatorProvenanceError,
    SizeMismatchError,
    compute_planned_prefetch_budget_bytes,
    publish_planner_decision_via_oracle,
    retrieve_image_with_cache,
    run_cache_plan_and_prefetch,
    run_strategy_simulation,
    select_prefetch_candidates,
    simulate_single_strategy,
)
from backend.cache.simulator import _load_and_verify_test_predictions
from backend.crypto_storage import (
    create_synthetic_png,
    encrypt_image,
    save_cold_copy,
    save_key,
    sha256_bytes,
)
from backend.db import (
    StateTransitionError,
    assert_test_database_url,
    get_completed_user_served_bytes,
    get_connection,
    get_latest_cache_plan,
    get_ml_forecast,
    init_test_schema,
    insert_image,
    list_ml_forecasts,
    record_access_log,
    truncate_test_tables,
    update_ml_forecast_should_cache,
)
from backend.image_flow import AccessDeniedError, IntegrityMismatchError
from backend.ipfs_client import (
    DEFAULT_IPFS_API_URL,
    IpfsError,
    ipfs_add_and_pin,
    ipfs_cat,
    ipfs_version,
)
from ml.config import REPO_ROOT
from oracle.preparation import (
    EXPECTED_PRODUCTION_MODEL_SHA256,
    load_verified_oracle_forecaster,
)
from oracle.reports import verify_offchain_report_against_audit
from oracle.service import OracleService, _is_model_registered

# Publicly known Hardhat local account #3 key (strictly localhost chainId=31337 tests only).
HARDHAT_ORACLE_KEY = (
    "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6"
)
OWNER_ADDR = "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65"
BUYER_ADDR = "0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc"
UNAUTH_ADDR = "0x976EA74026E726554dB657fA54763abd0C3a0aa9"
REG_ADDR = "0x5FbDB2315678afecb367f032d93F642f64180aa3"
DEP_CACHE = "hardhat-lab3-08-test"


def _resolve_test_db_url() -> str:
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / ".env")
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL is not set; start local PostgreSQL 18 first.")
    assert_test_database_url(url)
    return url


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = _resolve_test_db_url()
    params = assert_test_database_url(url)
    with get_connection(url) as conn:
        init_test_schema(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return url


@pytest.fixture()
def clean_db(test_db_url: str) -> str:
    params = assert_test_database_url(test_db_url)
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return test_db_url


@pytest.fixture(scope="session")
def verified_forecaster():
    return load_verified_oracle_forecaster()


def _key(img_id: int, *, chain_id: int = LOCAL_CHAIN_ID, dep: str = DEP_CACHE, reg: str = REG_ADDR) -> CacheKey:
    return CacheKey(chain_id=chain_id, deployment_id=dep, registry_address=reg, image_id=img_id)


# ---------------------------------------------------------------------------
# 1. RAMCache Unit Tests (LRU, eviction, oversize, replacement, scope, reservations)
# ---------------------------------------------------------------------------


def test_ram_cache_lru_order_multi_eviction_oversize_replace_and_scope_isolation() -> None:
    cache = RAMCache(capacity_bytes=1000)

    k1, k2, k3, k4 = _key(1), _key(2), _key(3), _key(4)
    # Miss on empty cache
    assert cache.get(k1) is None
    assert cache.stats().misses == 1

    # Put 3 items totaling 900 B (fits inside 1000 B)
    assert cache.put(k1, b"a" * 300) is True
    assert cache.put(k2, b"b" * 300) is True
    assert cache.put(k3, b"c" * 300) is True
    assert cache.keys_lru_order() == [k1, k2, k3]

    # Access k1 -> promotes k1 to MRU, so LRU order becomes [k2, k3, k1]
    assert cache.get(k1) == b"a" * 300
    assert cache.keys_lru_order() == [k2, k3, k1]
    assert cache.stats().hits == 1

    # Oversize object (> capacity_bytes) MUST be rejected without evicting ready entries!
    assert cache.put(_key(99), b"x" * 1001) is False
    assert cache.keys_lru_order() == [k2, k3, k1]
    assert cache.stats().rejected_oversize == 1
    assert cache.stats().used_bytes == 900

    # Insert k4 of 650 B -> requires evicting BOTH k2 and k3 (leaving k1=300 + k4=650 = 950 <= 1000)
    assert cache.put(k4, b"d" * 650) is True
    assert cache.keys_lru_order() == [k1, k4]
    assert cache.stats().used_bytes == 950
    assert cache.stats().evictions == 2

    # Replace existing k1 (300 -> 350 B): accounts for delta (+50 B) without double-counting!
    assert cache.put(k1, b"A" * 350) is True
    assert cache.stats().used_bytes == 1000
    assert cache.get(k1) == b"A" * 350

    # Deployment / chain / registry scope isolation: same image_id=1 in another deployment is a distinct key!
    k1_other_dep = _key(1, dep="other-deployment")
    assert cache.contains(k1_other_dep) is False
    assert cache.get(k1_other_dep) is None
    assert cache.stats().capacity_violations == 0


def test_ram_cache_reservation_commit_cancel_and_size_mismatch_no_double_accounting() -> None:
    cache = RAMCache(capacity_bytes=1000)
    k1, k2 = _key(1), _key(2)
    assert cache.put(k1, b"1" * 400) is True

    # Reserve 700 B for k2 -> evicts k1 (400 B) so 0 + 700 <= 1000
    res = cache.reserve(k2, 700)
    assert res is not None
    st = cache.stats()
    assert st.used_bytes == 0 and st.reserved_bytes == 700 and st.evictions == 1

    # Size mismatch on commit -> raises SizeMismatchError AND releases reservation cleanly (0 leak!)
    with pytest.raises(SizeMismatchError):
        cache.commit_reservation(res, b"2" * 699)
    assert cache.stats().reserved_bytes == 0
    assert cache.stats().used_bytes == 0
    assert cache.contains(k2) is False

    # Releasing an already-finalized reservation is a safe no-op (no negative counters!)
    assert cache.release_reservation(res) is False
    assert cache.stats().reserved_bytes == 0

    # Successful reserve + commit
    res2 = cache.reserve(k2, 600)
    assert res2 is not None
    assert cache.commit_reservation(res2, b"2" * 600) is True
    assert cache.stats().used_bytes == 600
    assert cache.stats().reserved_bytes == 0
    assert cache.get(k2) == b"2" * 600


# ---------------------------------------------------------------------------
# 2. Fail-Closed Safe Retrieval Tests (RAM -> IPFS -> Cold, denied on cache hit, tamper)
# ---------------------------------------------------------------------------


def test_retrieve_image_with_cache_fail_closed_access_and_integrity_on_cache_hit(tmp_path: Path) -> None:
    png = create_synthetic_png(variant=1)
    orig_hash = sha256_bytes(png)
    enc, aes_key = encrypt_image(png)
    cid = "bafybeisafecachetest01"

    cold_dir = tmp_path / "cold"
    keys_dir = tmp_path / "keys"
    save_cold_copy(cold_dir, cid, enc)
    save_key(keys_dir, 1, aes_key)

    cache = RAMCache(capacity_bytes=len(enc) * 4)
    key = _key(1)
    ipfs_calls = 0

    def fake_ipfs_cat(c: str) -> bytes:
        nonlocal ipfs_calls
        ipfs_calls += 1
        assert c == cid
        return enc

    record = {"cid": cid, "original_hash": orig_hash}

    # 1) Cache miss -> fetches from IPFS, verifies AES-GCM + SHA-256, populates encrypted RAMCache.
    r1 = retrieve_image_with_cache(
        cache=cache,
        cache_key=key,
        user_address=BUYER_ADDR,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img, usr: usr == BUYER_ADDR,
        get_record_fn=lambda _img: record,
        ipfs_cat_fn=fake_ipfs_cat,
        expected_encrypted_size=len(enc),
    )
    assert r1.source == "ipfs" and r1.plaintext == png and r1.cached_after_fetch is True
    assert ipfs_calls == 1
    # Verify RAM cache stores ONLY encrypted bytes (NOT plaintext PNG!)
    assert cache.get(key) == enc and cache.get(key) != png

    # 2) Cache hit for authorized user -> zero IPFS calls!
    r2 = retrieve_image_with_cache(
        cache=cache,
        cache_key=key,
        user_address=BUYER_ADDR,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda img, usr: usr == BUYER_ADDR,
        get_record_fn=lambda _img: record,
        ipfs_cat_fn=fake_ipfs_cat,
        expected_encrypted_size=len(enc),
    )
    assert r2.source == "ram_cache" and r2.plaintext == png
    assert ipfs_calls == 1

    # 3) Denied access EVEN WHEN cached in RAM -> fail-closed AccessDeniedError!
    with pytest.raises(AccessDeniedError):
        retrieve_image_with_cache(
            cache=cache,
            cache_key=key,
            user_address=UNAUTH_ADDR,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda img, usr: usr == BUYER_ADDR,
            get_record_fn=lambda _img: record,
            ipfs_cat_fn=fake_ipfs_cat,
        )

    # 4) Access check RPC error EVEN WHEN cached in RAM -> fail-closed AccessDeniedError!
    with pytest.raises(AccessDeniedError):
        retrieve_image_with_cache(
            cache=cache,
            cache_key=key,
            user_address=BUYER_ADDR,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda _img, _usr: (_ for _ in ()).throw(ConnectionError("RPC down")),
            get_record_fn=lambda _img: record,
            ipfs_cat_fn=fake_ipfs_cat,
        )

    # 5) Tampered ciphertext in RAM cache -> rejected with IntegrityMismatchError AND evicted!
    tampered = bytearray(enc)
    tampered[-1] ^= 0xFF
    cache.put(key, bytes(tampered))
    with pytest.raises(IntegrityMismatchError):
        retrieve_image_with_cache(
            cache=cache,
            cache_key=key,
            user_address=BUYER_ADDR,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda _img, _usr: True,
            get_record_fn=lambda _img: record,
            ipfs_cat_fn=fake_ipfs_cat,
        )
    assert cache.contains(key) is False

    # 6) IPFS failure falls back to cold storage cleanly and caches verified encrypted copy!
    r3 = retrieve_image_with_cache(
        cache=cache,
        cache_key=key,
        user_address=BUYER_ADDR,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda _img, _usr: True,
        get_record_fn=lambda _img: record,
        ipfs_cat_fn=lambda _c: (_ for _ in ()).throw(IpfsError("Kubo unavailable")),
        expected_encrypted_size=len(enc),
    )
    assert r3.source == "cold_storage" and r3.plaintext == png and cache.contains(key) is True


# ---------------------------------------------------------------------------
# 3. Cache Planner Ranking, Budget, Fallback, PostgreSQL & Mode Isolation Tests
# ---------------------------------------------------------------------------


def test_planner_density_ranking_tiebreak_zero_demand_and_nfr03_budget() -> None:
    # NFR-03 budget: 20% of trailing daily user-served bytes, capped by capacity; 0 when no history.
    b_zero, src_zero = compute_planned_prefetch_budget_bytes(
        capacity_bytes=10_000, trailing_avg_daily_user_bytes=0.0
    )
    assert b_zero == 0 and src_zero == "conservative_no_history"

    b_hist, src_hist = compute_planned_prefetch_budget_bytes(
        capacity_bytes=10_000, trailing_avg_daily_user_bytes=20_000.0, max_prefetch_ratio=0.20
    )
    assert b_hist == 4_000 and src_hist == "trailing_completed_user_traffic"

    b_cap, _ = compute_planned_prefetch_budget_bytes(
        capacity_bytes=10_000, trailing_avg_daily_user_bytes=100_000.0, max_prefetch_ratio=0.20
    )
    assert b_cap == 10_000  # Capped by capacity_bytes!

    # Candidate ranking: score = predicted_count / encrypted_size_bytes, deterministic tie-breaking.
    candidates = [
        CandidateScore(image_id=10, predicted_count=0.0, encrypted_size_bytes=100, already_cached=False),
        CandidateScore(image_id=2, predicted_count=10.0, encrypted_size_bytes=200, already_cached=False),  # score=0.05
        CandidateScore(image_id=1, predicted_count=10.0, encrypted_size_bytes=200, already_cached=False),  # score=0.05 (wins tie via image_id=1 < 2!)
        CandidateScore(image_id=3, predicted_count=20.0, encrypted_size_bytes=100, already_cached=True),   # score=0.20 already cached (0 transfer cost!)
        CandidateScore(image_id=4, predicted_count=5.0, encrypted_size_bytes=150, already_cached=False, has_full_history=False),  # cold-start excluded
        CandidateScore(image_id=5, predicted_count=50.0, encrypted_size_bytes=9999, already_cached=False),  # oversize excluded
    ]
    decisions = select_prefetch_candidates(
        candidates, capacity_bytes=1000, prefetch_budget_bytes=250, require_full_history=True
    )
    by_id = {d.image_id: d for d in decisions}

    assert by_id[3].should_cache is True and by_id[3].action == "skip_already_cached"
    # Between equal-score image #1 and #2 (each 200 B), budget 250 B admits #1 first (image_id tie-break) and rejects #2!
    assert by_id[1].should_cache is True and by_id[1].action == "prefetch"
    assert by_id[2].should_cache is False and by_id[2].reason == "exceeds_prefetch_budget"
    assert by_id[10].should_cache is False and by_id[10].reason == "zero_predicted_demand"
    assert by_id[4].should_cache is False and by_id[4].reason == "cold_start_insufficient_history"
    assert by_id[5].should_cache is False and by_id[5].reason == "oversize_gt_capacity"


def test_planner_orders_exclusions_and_preserves_scores_and_metadata() -> None:
    decisions = select_prefetch_candidates(
        [
            CandidateScore(4, float("nan"), 0, False, has_full_history=False),
            CandidateScore(3, 25.0, 101, False, has_full_history=False),
            CandidateScore(2, 1.0, 50, False, has_full_history=False, forecast_id=42, dataset_image_id=783),
            CandidateScore(6, 5.0, 50, True),
            CandidateScore(5, 15.0, 75, False),
        ],
        capacity_bytes=100,
        prefetch_budget_bytes=75,
    )
    assert [(d.image_id, d.reason, d.score) for d in decisions] == [
        (5, "selected_by_density_score", 0.2),
        (6, "exceeds_capacity", 0.1),
        (2, "cold_start_insufficient_history", 0.02),
        (3, "oversize_gt_capacity", 0.0),
        (4, "zero_predicted_demand", 0.0),
    ]
    assert decisions[2].forecast_id == 42 and decisions[2].dataset_image_id == 783
    assert decisions[4].predicted_count == 0.0


def test_planner_prefers_identical_decision_then_uses_undecided_forecast(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    from backend.db import save_ml_forecast

    png = create_synthetic_png(variant=1)
    blob, key = encrypt_image(png)
    save_key(tmp_path / "keys", 1, key)
    scope = dict(chain_id=LOCAL_CHAIN_ID, deployment_id=DEP_CACHE, registry_address=REG_ADDR)
    with get_connection(clean_db) as conn:
        insert_image(
            conn, **scope, image_id=1, owner_address=OWNER_ADDR, title="Forecast reuse",
            mime_type="image/png", size_bytes=len(png), encrypted_size_bytes=len(blob),
            cid="bafkreireuse1", original_hash=sha256_bytes(png).hex(),
            cold_path=str(tmp_path / "cold" / "bafkreireuse1.enc"), dataset_image_id=783,
            registered_at=datetime(2026, 9, 20, tzinfo=timezone.utc),
        )

    plan = dict(
        **scope, database_url=clean_db, cache=RAMCache(capacity_bytes=len(blob)),
        forecast_date=date(2026, 10, 5), mode="synthetic_demo", forecaster=verified_forecaster,
        cold_dir=tmp_path / "cold", keys_dir=tmp_path / "keys", ipfs_cat_fn=lambda _: blob,
    )
    first = run_cache_plan_and_prefetch(**plan, explicit_prefetch_budget_bytes=0)
    original_id = first.decisions[0].forecast_id
    assert first.decisions[0].should_cache is False
    with get_connection(clean_db) as conn:
        row = get_ml_forecast(conn, **scope, forecast_id=original_id)
        assert row is not None
        pending = save_ml_forecast(
            conn, **scope, image_id=1, model_sha256=row["model_sha256"], forecast_date=row["forecast_date"],
            period_start=row["period_start"], period_end=row["period_end"], mode=row["mode"],
            feature_source=row["feature_source"], dataset_image_id=row["dataset_image_id"],
            features=row["features_json"], raw_prediction=row["raw_prediction"],
            predicted_count=row["predicted_count"], interval_low=row["interval_low"],
            interval_high=row["interval_high"], nominal_coverage=row["nominal_coverage"],
            clipped_to_zero=row["clipped_to_zero"], shap_values=row["shap_values_json"],
            base_value=row["base_value"], should_cache=None,
        )

    repeat = run_cache_plan_and_prefetch(**plan, explicit_prefetch_budget_bytes=0)
    assert repeat.decisions[0].forecast_id == original_id
    selected = run_cache_plan_and_prefetch(**plan, explicit_prefetch_budget_bytes=len(blob))
    assert selected.decisions[0].forecast_id == pending["forecast_id"]
    assert selected.items[0]["reused_forecast"] is True
    assert selected.actual_prefetch_bytes_cached == len(blob)
    with get_connection(clean_db) as conn:
        forecasts = list_ml_forecasts(conn, **scope)
        assert {f["forecast_id"]: f["should_cache"] for f in forecasts} == {
            original_id: False, pending["forecast_id"]: True,
        }


def test_planner_postgresql_persistence_repeat_prefetch_mode_isolation_and_lru_fallback(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    png1 = create_synthetic_png(variant=1)
    enc1, k1 = encrypt_image(png1)
    cid1 = "bafybeiplanimg1"
    cold_dir = tmp_path / "cold"
    saved_cold1 = save_cold_copy(cold_dir, cid1, enc1)

    png2 = create_synthetic_png(variant=2)
    enc2, k2 = encrypt_image(png2)
    cid2 = "bafybeiplanimg2"
    saved_cold2 = save_cold_copy(cold_dir, cid2, enc2)

    with get_connection(clean_db) as conn:
        insert_image(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=DEP_CACHE,
            registry_address=REG_ADDR,
            image_id=1,
            owner_address=OWNER_ADDR,
            title="Plan Img 1",
            mime_type="image/png",
            size_bytes=len(png1),
            encrypted_size_bytes=len(enc1),
            cid=cid1,
            original_hash=sha256_bytes(png1).hex(),
            cold_path=str(saved_cold1),
            dataset_image_id=783,
            registered_at=datetime(2026, 9, 20, 0, 0, tzinfo=timezone.utc),
        )
        insert_image(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=DEP_CACHE,
            registry_address=REG_ADDR,
            image_id=2,
            owner_address=OWNER_ADDR,
            title="Plan Img 2 (no dataset mapping)",
            mime_type="image/png",
            size_bytes=len(png2),
            encrypted_size_bytes=len(enc2),
            cid=cid2,
            original_hash=sha256_bytes(png2).hex(),
            cold_path=str(saved_cold2),
            dataset_image_id=None,
            registered_at=datetime(2026, 9, 20, 0, 0, tzinfo=timezone.utc),
        )
        # Seed completed past user traffic over 7 days before 2026-10-05 for live_runtime budget & features.
        for day_offset in range(1, 8):
            d_ts = datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc) - timedelta(days=day_offset)
            for _ in range(5):
                record_access_log(
                    conn,
                    chain_id=LOCAL_CHAIN_ID,
                    deployment_id=DEP_CACHE,
                    registry_address=REG_ADDR,
                    image_id=1,
                    requester_address=BUYER_ADDR,
                    request_type="user",
                    status="success",
                    source="ipfs",
                    duration_ms=25,
                    bytes_served=len(enc1),
                    timestamp=d_ts,
                )

    keys_dir = tmp_path / "keys"
    save_key(keys_dir, 1, k1)
    save_key(keys_dir, 2, k2)

    cache = RAMCache(capacity_bytes=len(enc1) * 10)
    ipfs_blobs = {cid1: enc1, cid2: enc2}
    ipfs_fetch_counts = {cid1: 0, cid2: 0}

    def counting_ipfs(c: str) -> bytes:
        ipfs_fetch_counts[c] += 1
        return ipfs_blobs[c]

    # 1) live_runtime run: uses completed access_log traffic (avg daily = 5*len(enc1), 20% = len(enc1)!).
    now_ts = datetime(2026, 10, 5, 0, 5, tzinfo=timezone.utc)
    res_live = run_cache_plan_and_prefetch(
        database_url=clean_db,
        cache=cache,
        chain_id=LOCAL_CHAIN_ID,
        deployment_id=DEP_CACHE,
        registry_address=REG_ADDR,
        forecast_date=date(2026, 10, 5),
        mode="live_runtime",
        ipfs_cat_fn=counting_ipfs,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        forecaster=verified_forecaster,
        now=now_ts,
    )
    assert res_live.fallback_mode is False
    assert res_live.budget_source == "trailing_completed_user_traffic"
    assert res_live.planned_prefetch_budget_bytes == len(enc1)
    assert res_live.actual_prefetch_bytes_cached == len(enc1)
    assert cache.contains(_key(1)) is True
    assert ipfs_fetch_counts[cid1] == 1

    # Verify explicit should_cache persisted on ml_forecasts AND plan saved in cache_plans!
    with get_connection(clean_db) as conn:
        latest_live = get_latest_cache_plan(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=DEP_CACHE,
            registry_address=REG_ADDR,
            mode="live_runtime",
        )
        assert latest_live is not None and latest_live["status"] == "completed"
        assert (
            get_latest_cache_plan(
                conn,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id=DEP_CACHE,
                registry_address=REG_ADDR,
                mode="synthetic_demo",
            )
            is None
        )
        fcs = list_ml_forecasts(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=DEP_CACHE,
            registry_address=REG_ADDR,
            mode="live_runtime",
        )
        by_img_fc = {int(f["image_id"]): f for f in fcs}
        assert by_img_fc[1]["should_cache"] is True
        # Confirm prefetch event logged with request_type='prefetch' (NOT counted as 'user'!)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM access_log WHERE request_type = 'prefetch' AND status = 'success'")
            assert int(cur.fetchone()["n"]) == 1

    # 2) Repeat prefetch run when Image #1 is ALREADY cached -> skips transfer (0 additional IPFS fetches!).
    res_repeat = run_cache_plan_and_prefetch(
        database_url=clean_db,
        cache=cache,
        chain_id=LOCAL_CHAIN_ID,
        deployment_id=DEP_CACHE,
        registry_address=REG_ADDR,
        forecast_date=date(2026, 10, 5),
        mode="live_runtime",
        ipfs_cat_fn=counting_ipfs,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        forecaster=verified_forecaster,
        now=now_ts + timedelta(minutes=5),
    )
    assert res_repeat.actual_prefetch_bytes_transferred == 0
    assert ipfs_fetch_counts[cid1] == 1
    item1_repeat = next(it for it in res_repeat.items if it["image_id"] == 1)
    assert item1_repeat["transfer_status"] == "skipped_already_cached"
    assert item1_repeat["reused_forecast"] is True
    assert item1_repeat["in_ram_cache_after"] is True

    # 3) Fallback to LRU when model SHA-256 verification fails -> records fallback_lru, never fakes forecast!
    res_fb = run_cache_plan_and_prefetch(
        database_url=clean_db,
        cache=cache,
        chain_id=LOCAL_CHAIN_ID,
        deployment_id=DEP_CACHE,
        registry_address=REG_ADDR,
        forecast_date=date(2026, 10, 5),
        mode="live_runtime",
        ipfs_cat_fn=counting_ipfs,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        forecaster=None,
        forecaster_loader=lambda: (_ for _ in ()).throw(RuntimeError("Tampered model SHA-256 mismatch")),
        now=now_ts + timedelta(minutes=10),
    )
    assert res_fb.fallback_mode is True
    assert res_fb.plan_row["status"] == "fallback_lru"
    assert res_fb.plan_row["model_sha256"] is None
    assert "Tampered model SHA-256" in (res_fb.fallback_reason or "")
    # Reactive RAMCache still works seamlessly during ML fallback!
    assert cache.get(_key(1)) == enc1


# ---------------------------------------------------------------------------
# 4. Strategy Simulator Reproducibility & No-Future-Leakage Tests
# ---------------------------------------------------------------------------


def test_simulator_reproducible_and_strictly_no_future_leakage(tmp_path: Path) -> None:
    # 1) Full 5-strategy simulation on frozen TEST is 100% deterministic across runs.
    out1 = tmp_path / "sim1"
    out2 = tmp_path / "sim2"
    r1 = run_strategy_simulation(output_dir=out1)
    r2 = run_strategy_simulation(output_dir=out2)
    assert r1 == r2
    assert (out1 / "strategy_comparison.json").is_file()
    assert (out1 / "strategy_comparison.csv").is_file()
    assert len(r1["strategies"]) == 5
    for s in r1["strategies"]:
        assert s["user_requests"] == 15779
        assert s["capacity_violations"] == 0
        assert s["nfr04_pass"] is True
        assert s["prefetch_bytes_ratio"] <= 0.20

    # 2) Strict no-future-leakage proof:
    # Changing Day 1's actual user requests MUST NOT change Day 1's planned prefetch budget or prefetch bytes!
    sizes = {1: 1000, 2: 1000}
    preds = {"2026-10-19": {1: 5.0, 2: 2.0}}
    prior_bytes = [10_000]  # 20% = 2000 B -> enough to prefetch both #1 and #2 before Day 1!

    m_small_day1 = simulate_single_strategy(
        strategy_id="lightgbm",
        display_name="LightGBM",
        model_id="lightgbm",
        test_dates=["2026-10-19"],
        requests_by_test_date={"2026-10-19": [(1, "2026-10-19T01:00:00Z", 1)]},
        prior_daily_user_bytes=prior_bytes,
        predictions_by_date=preds,
        encrypted_sizes=sizes,
        capacity_bytes=2500,
    )
    m_huge_day1 = simulate_single_strategy(
        strategy_id="lightgbm",
        display_name="LightGBM",
        model_id="lightgbm",
        test_dates=["2026-10-19"],
        requests_by_test_date={
            "2026-10-19": [(i, f"2026-10-19T01:{i:02d}:00Z", 1) for i in range(1, 51)]
        },
        prior_daily_user_bytes=prior_bytes,
        predictions_by_date=preds,
        encrypted_sizes=sizes,
        capacity_bytes=2500,
    )
    # Day 1 planned budget and Day 1 prefetched bytes are IDENTICAL despite 50x different Day 1 user traffic!
    assert m_small_day1.planned_prefetch_budget_total_bytes == m_huge_day1.planned_prefetch_budget_total_bytes == 2000
    assert m_small_day1.prefetch_bytes == m_huge_day1.prefetch_bytes == 2000


# ---------------------------------------------------------------------------
# 5. Live End-to-End Integration Test (PostgreSQL 18.7 + IPFS Kubo + Hardhat)
# ---------------------------------------------------------------------------


def _live_services_available(ipfs_url: str) -> tuple[bool, str]:
    manifest = get_manifest_path(REPO_ROOT, "localhost")
    if not manifest.is_file():
        return False, "runtime/local-deployment.json missing"
    try:
        ipfs_version(ipfs_url, timeout=2.0)
        load_deployment(manifest, REPO_ROOT, timeout=2.0, load_env_signers=False)
    except Exception as exc:
        return False, str(exc)
    return True, "ok"


def test_integration_prefetch_first_user_cache_hit_denied_access_and_oracle_cache_planner_audit(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Live E2E on PostgreSQL 18.7 + IPFS Kubo + Hardhat Network:
    1) Register encrypted image on-chain (NO user download warmup!).
    2) Cache Planner decides should_cache=True, saves plan, prefetches into RAMCache.
    3) First authorized user request hits RAMCache directly & verifies original SHA-256.
    4) Unauthorized user request is denied fail-closed EVEN ON cache hit.
    5) Decision is published via OracleService with decision_source='cache_planner' reusing
       the EXACT ml_forecasts row (zero duplicate forecasts), verified on-chain!
    """
    ipfs_url = os.getenv("IPFS_API_URL", DEFAULT_IPFS_API_URL)
    ok, reason = _live_services_available(ipfs_url)
    if not ok:
        pytest.skip(f"Live local Hardhat + Kubo not running ({reason})")

    manifest = get_manifest_path(REPO_ROOT, "localhost")
    ctx = load_deployment(manifest, REPO_ROOT, load_env_signers=False)
    oracle_addr = get_active_oracle(ctx)
    owner_addr = ctx.accounts["owner"]
    buyer_addr = ctx.accounts["buyer"]

    png_bytes = create_synthetic_png(variant=2)
    orig_hash = sha256_bytes(png_bytes)
    enc_bytes, aes_key = encrypt_image(png_bytes)
    img_cid = ipfs_add_and_pin(enc_bytes, api_url=ipfs_url, filename="lab3_08_e2e.enc")

    img_id, _ = register_image_on_chain(ctx, owner=owner_addr, cid=img_cid, original_hash=orig_hash)
    price_wei = 10_000_000_000_000_000  # 0.01 ETH
    set_sale(ctx, owner=owner_addr, image_id=img_id, price_wei=price_wei, enabled=True)
    latest_ts = int(ctx.w3.eth.get_block("latest")["timestamp"])
    buy_access(ctx, buyer=buyer_addr, image_id=img_id, price_wei=price_wei, deadline=latest_ts + 3600)

    dep_id = f"live-cache-e2e-{img_id}"
    cold_dir = tmp_path / "cold" / str(ctx.chain_id) / dep_id
    keys_dir = tmp_path / "keys"
    saved_cold = save_cold_copy(cold_dir, img_cid, enc_bytes)
    save_key(keys_dir, img_id, aes_key)

    with get_connection(clean_db) as conn:
        insert_image(
            conn,
            chain_id=ctx.chain_id,
            deployment_id=dep_id,
            registry_address=ctx.image_registry.address,
            image_id=img_id,
            owner_address=owner_addr,
            title=f"Live Cache E2E #{img_id}",
            mime_type="image/png",
            size_bytes=len(png_bytes),
            encrypted_size_bytes=len(enc_bytes),
            cid=img_cid,
            original_hash=orig_hash.hex(),
            cold_path=str(saved_cold),
            dataset_image_id=783,
            registered_at=datetime(2026, 9, 25, 0, 0, tzinfo=timezone.utc),
        )

    cache = RAMCache(capacity_bytes=len(enc_bytes) * 10)
    key = CacheKey(
        chain_id=ctx.chain_id,
        deployment_id=dep_id,
        registry_address=ctx.image_registry.address,
        image_id=img_id,
    )
    assert cache.contains(key) is False  # Strictly NOT warmed before prefetch!

    # Step 2: Cache Planner runs real LightGBM lgbm_11, saves plan, prefetches encrypted image into RAMCache!
    plan_res = run_cache_plan_and_prefetch(
        database_url=clean_db,
        cache=cache,
        chain_id=ctx.chain_id,
        deployment_id=dep_id,
        registry_address=ctx.image_registry.address,
        forecast_date=date(2026, 10, 5),
        mode="synthetic_demo",
        ipfs_cat_fn=lambda c: ipfs_cat(c, api_url=ipfs_url),
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        forecaster=verified_forecaster,
        explicit_prefetch_budget_bytes=len(enc_bytes) * 2,
    )
    assert plan_res.fallback_mode is False
    assert plan_res.actual_prefetch_bytes_cached == len(enc_bytes)
    assert cache.contains(key) is True
    planner_decision = next(d for d in plan_res.decisions if d.image_id == img_id)
    assert planner_decision.should_cache is True and planner_decision.forecast_id is not None

    # Step 3: FIRST authorized user download gets a direct RAM cache hit & verifies original SHA-256!
    ipfs_called_during_user_read = False

    def fail_if_ipfs_called(_c: str) -> bytes:
        nonlocal ipfs_called_during_user_read
        ipfs_called_during_user_read = True
        raise AssertionError("IPFS must not be called on a prefetched RAM cache hit!")

    from backend.blockchain_client import get_image_record

    user_read = retrieve_image_with_cache(
        cache=cache,
        cache_key=key,
        user_address=buyer_addr,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda i, u: check_access(ctx, i, u),
        get_record_fn=lambda i: get_image_record(ctx, i),
        ipfs_cat_fn=fail_if_ipfs_called,
        expected_encrypted_size=len(enc_bytes),
    )
    assert user_read.source == "ram_cache"
    assert user_read.plaintext == png_bytes
    assert user_read.computed_hash_hex == "0x" + orig_hash.hex()
    assert ipfs_called_during_user_read is False

    # Step 4: Unauthorized user is denied fail-closed EVEN THOUGH image is resident in RAMCache!
    with pytest.raises(AccessDeniedError):
        retrieve_image_with_cache(
            cache=cache,
            cache_key=key,
            user_address=UNAUTH_ADDR,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda i, u: check_access(ctx, i, u),
            get_record_fn=lambda i: get_image_record(ctx, i),
            ipfs_cat_fn=fail_if_ipfs_called,
        )

    # Step 5: Publish planner decision via OracleService (decision_source='cache_planner', exact forecast_id!).
    oracle_svc = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,
        deployment_id=dep_id,
        oracle_address=oracle_addr,
        oracle_private_key=HARDHAT_ORACLE_KEY,
        forecaster=verified_forecaster,
        oracle_artifacts_dir=tmp_path / "oracle_out",
        ipfs_api_url=ipfs_url,
    )
    prepared, proc_res = publish_planner_decision_via_oracle(
        oracle_service=oracle_svc,
        plan_result=plan_res,
        image_id=img_id,
    )
    assert proc_res.status == "confirmed"
    assert proc_res.audit_id is not None and proc_res.audit_id >= 1
    assert proc_res.model_registered is True
    # Confirm ZERO duplicate ml_forecasts rows were created and oracle_jobs links exact planner forecast_id!
    assert int(prepared.job["forecast_id"]) == planner_decision.forecast_id
    with get_connection(clean_db) as conn:
        fcs = list_ml_forecasts(
            conn,
            chain_id=ctx.chain_id,
            deployment_id=dep_id,
            registry_address=ctx.image_registry.address,
        )
        assert len(fcs) == 1 and int(fcs[0]["forecast_id"]) == planner_decision.forecast_id

    # Independently verify on-chain audit record & IPFS report decisionSource == 'cache_planner'!
    onchain_audit = get_audit_record(ctx, proc_res.audit_id)
    assert onchain_audit["should_cache"] is True
    assert _is_model_registered(ctx, verified_forecaster.model_version_bytes32) is True
    ipfs_rep_bytes = ipfs_cat(str(proc_res.report_uri).removeprefix("ipfs://"), api_url=ipfs_url)
    ipfs_rep = json.loads(ipfs_rep_bytes.decode("utf-8"))
    assert ipfs_rep["cachingDecision"] == {"shouldCache": True, "decisionSource": "cache_planner"}
    ver = verify_offchain_report_against_audit(
        report_bytes=ipfs_rep_bytes,
        input_bytes=prepared.input_bytes,
        onchain_audit=onchain_audit,
        expected_oracle_address=oracle_addr,
        expected_report_uri=proc_res.report_uri,
    )
    assert ver["verified"] is True


# ---------------------------------------------------------------------------
# 6. LAB3-08R Hardening Regression Tests (Findings 1, 2, 3, 5, 6)
# ---------------------------------------------------------------------------


def test_regression_prefetch_mandatory_crypto_verification_and_sibling_cold_isolation(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Finding 1: Prefetch rejects missing verifier, tampered AES-GCM/SHA-256, and sibling cold_path escape."""
    png1 = create_synthetic_png(variant=1)
    enc1, key1 = encrypt_image(png1)
    cid1 = "bafkreiprefetchcryptocheck1"
    # Construct tampered ciphertext that preserves valid HIMG header AND exact length!
    tampered_enc1 = bytearray(enc1)
    tampered_enc1[-1] ^= 0xFF
    tampered_bytes = bytes(tampered_enc1)
    assert len(tampered_bytes) == len(enc1)

    # Also test valid AES-GCM ciphertext encrypting DIFFERENT plaintext (wrong SHA-256 vs original_hash).
    wrong_png = create_synthetic_png(variant=2)
    wrong_enc, key2 = encrypt_image(wrong_png)
    cid2 = "bafkreiprefetchwronghash2"

    # Sibling deployment cold directory (MUST NOT be readable from dep_a's planner!).
    cold_dep_a = tmp_path / "cold" / "31337" / "dep-a"
    cold_dep_b = tmp_path / "cold" / "31337" / "dep-b"
    sibling_blob = save_cold_copy(cold_dep_b, "bafkreisibling3", enc1)
    cold_dep_a.mkdir(parents=True, exist_ok=True)
    keys_dir = tmp_path / "keys"
    save_key(keys_dir, 1, key1)
    save_key(keys_dir, 2, key2)
    save_key(keys_dir, 3, key1)

    with get_connection(clean_db) as conn:
        for img_id, cid, size_p, size_e, orig_h, cpath, ds_id in (
            (1, cid1, len(png1), len(enc1), sha256_bytes(png1).hex(), str(cold_dep_a / f"{cid1}.enc"), 783),
            (2, cid2, len(wrong_png), len(wrong_enc), sha256_bytes(png1).hex(), str(cold_dep_a / f"{cid2}.enc"), 70),
            (3, "bafkreisibling3", len(png1), len(enc1), sha256_bytes(png1).hex(), str(sibling_blob), 658),
        ):
            insert_image(
                conn,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id="dep-a",
                registry_address=REG_ADDR,
                image_id=img_id,
                owner_address=OWNER_ADDR,
                title=f"Hardening #{img_id}",
                mime_type="image/png",
                size_bytes=size_p,
                encrypted_size_bytes=size_e,
                cid=cid,
                original_hash=orig_h,
                cold_path=cpath,
                dataset_image_id=ds_id,
                registered_at=datetime(2026, 9, 20, 0, 0, tzinfo=timezone.utc),
            )

    cache = RAMCache(capacity_bytes=len(enc1) * 20)

    # 1) Calling without keys_dir AND without verify_ciphertext_fn MUST fail closed!
    with pytest.raises(CachePlannerError, match="Mandatory cryptographic prefetch verification"):
        run_cache_plan_and_prefetch(
            database_url=clean_db,
            cache=cache,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id="dep-a",
            registry_address=REG_ADDR,
            forecast_date=date(2026, 10, 5),
            mode="synthetic_demo",
            ipfs_cat_fn=lambda _c: enc1,
            cold_dir=cold_dep_a,
            forecaster=verified_forecaster,
            explicit_prefetch_budget_bytes=len(enc1) * 10,
        )

    # 2) Tampered AES-GCM (#1), wrong plaintext SHA-256 (#2), and sibling cold_path escape (#3) ALL rejected!
    def mock_ipfs(cid: str) -> bytes:
        if cid == cid1:
            return tampered_bytes
        if cid == cid2:
            return wrong_enc
        raise IpfsError("IPFS offline for #3; force cold storage lookup")

    res = run_cache_plan_and_prefetch(
        database_url=clean_db,
        cache=cache,
        chain_id=LOCAL_CHAIN_ID,
        deployment_id="dep-a",
        registry_address=REG_ADDR,
        forecast_date=date(2026, 10, 5),
        mode="synthetic_demo",
        ipfs_cat_fn=mock_ipfs,
        cold_dir=cold_dep_a,
        keys_dir=keys_dir,
        forecaster=verified_forecaster,
        explicit_prefetch_budget_bytes=len(enc1) * 10,
    )
    assert res.actual_prefetch_bytes_cached == 0
    assert cache.stats().used_bytes == 0
    assert cache.stats().reserved_bytes == 0
    by_id = {int(it["image_id"]): it for it in res.items}
    assert by_id[1]["transfer_status"] == "failed" and "AES-256-GCM" in by_id[1]["error"]
    assert by_id[2]["transfer_status"] == "failed" and "SHA-256 mismatch" in by_id[2]["error"]
    assert by_id[3]["transfer_status"] == "failed" and "escapes allowed deployment cold_dir" in by_id[3]["error"]
    assert all(it["in_ram_cache_after"] is False for it in res.items)


def test_regression_shared_daily_budget_quiet_days_eviction_repeat_and_concurrent_planners(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Finding 2: Quiet days count as 0; repeat after eviction cannot re-spend; concurrent planners share budget."""
    from concurrent.futures import ThreadPoolExecutor

    png1 = create_synthetic_png(variant=1)
    png2 = create_synthetic_png(variant=2)
    enc1, key1 = encrypt_image(png1)
    enc2, key2 = encrypt_image(png2)
    cid1, cid2 = "bafkreibudget1", "bafkreibudget2"
    cold_dir = tmp_path / "cold" / "31337" / "dep-budget"
    save_cold_copy(cold_dir, cid1, enc1)
    save_cold_copy(cold_dir, cid2, enc2)
    keys_dir = tmp_path / "keys"
    save_key(keys_dir, 1, key1)
    save_key(keys_dir, 2, key2)

    with get_connection(clean_db) as conn:
        for img_id, png, enc, cid, ds_id in (
            (1, png1, enc1, cid1, 783),
            (2, png2, enc2, cid2, 70),
        ):
            insert_image(
                conn,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id="dep-budget",
                registry_address=REG_ADDR,
                image_id=img_id,
                owner_address=OWNER_ADDR,
                title=f"Budget #{img_id}",
                mime_type="image/png",
                size_bytes=len(png),
                encrypted_size_bytes=len(enc),
                cid=cid,
                original_hash=sha256_bytes(png).hex(),
                cold_path=str(cold_dir / f"{cid}.enc"),
                dataset_image_id=ds_id,
                registered_at=datetime(2026, 9, 20, 0, 0, tzinfo=timezone.utc),
            )
        # Seed traffic ONLY on 1 of the 7 observed days before 2026-10-05 (6 quiet days MUST count as 0!).
        record_access_log(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id="dep-budget",
            registry_address=REG_ADDR,
            image_id=1,
            requester_address=BUYER_ADDR,
            request_type="user",
            status="success",
            source="ipfs",
            duration_ms=10,
            bytes_served=7000,
            timestamp=datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc),
        )
        traffic = get_completed_user_served_bytes(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id="dep-budget",
            registry_address=REG_ADDR,
            before_date=date(2026, 10, 5),
            lookback_days=7,
        )
        assert traffic["observed_days"] == 7
        assert traffic["active_traffic_days"] == 1
        assert abs(traffic["avg_daily_user_bytes"] - 1000.0) < 1e-9
        assert traffic["total_user_plaintext_bytes"] == len(png1)
        assert traffic["total_user_encrypted_bytes"] == len(enc1)

    # 1) Repeat run AFTER eviction MUST NOT re-spend the exhausted daily budget!
    cache = RAMCache(capacity_bytes=len(enc1) * 10)
    blobs = {cid1: enc1, cid2: enc2}
    res1 = run_cache_plan_and_prefetch(
        database_url=clean_db,
        cache=cache,
        chain_id=LOCAL_CHAIN_ID,
        deployment_id="dep-budget",
        registry_address=REG_ADDR,
        forecast_date=date(2026, 10, 5),
        mode="synthetic_demo",
        ipfs_cat_fn=lambda c: blobs[c],
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        forecaster=verified_forecaster,
        explicit_prefetch_budget_bytes=len(enc1),
    )
    assert res1.actual_prefetch_bytes_cached == len(enc1)
    assert res1.actual_prefetch_bytes_charged == len(enc1)
    # Evict image #1 and re-run for the SAME (scope, mode, forecast_date):
    cache.clear()
    res2 = run_cache_plan_and_prefetch(
        database_url=clean_db,
        cache=cache,
        chain_id=LOCAL_CHAIN_ID,
        deployment_id="dep-budget",
        registry_address=REG_ADDR,
        forecast_date=date(2026, 10, 5),
        mode="synthetic_demo",
        ipfs_cat_fn=lambda c: blobs[c],
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        forecaster=verified_forecaster,
        explicit_prefetch_budget_bytes=len(enc1),
    )
    assert res2.daily_budget_previously_consumed_bytes == len(enc1)
    assert res2.planned_prefetch_budget_bytes == 0
    assert res2.actual_prefetch_bytes_transferred == 0
    assert res2.actual_prefetch_bytes_cached == 0

    # 2) Concurrent launch of TWO planners on the SAME (scope, mode, next date 2026-10-06) shares ONE budget!
    cache_conc = RAMCache(capacity_bytes=len(enc1) * 10)
    daily_cap = len(enc1)  # Enough for ONLY 1 of the 2 images!

    def launch_planner(_idx: int):
        return run_cache_plan_and_prefetch(
            database_url=clean_db,
            cache=cache_conc,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id="dep-budget",
            registry_address=REG_ADDR,
            forecast_date=date(2026, 10, 6),
            mode="synthetic_demo",
            ipfs_cat_fn=lambda c: blobs[c],
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            forecaster=verified_forecaster,
            explicit_prefetch_budget_bytes=daily_cap,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(launch_planner, 0)
        f_b = pool.submit(launch_planner, 1)
        r_a, r_b = f_a.result(), f_b.result()

    assert r_a.actual_prefetch_bytes_charged + r_b.actual_prefetch_bytes_charged <= daily_cap
    assert r_a.actual_prefetch_bytes_cached + r_b.actual_prefetch_bytes_cached == len(enc1)


def test_regression_abc_selected_resident_not_evicted_by_plan_execution() -> None:
    """Finding 3: Exact A/B/C defect reproduction (capacity=100B, A=50B LRU, B=50B MRU, C=50B missing)."""
    cache = RAMCache(capacity_bytes=100)
    kA, kB, kC, kD = _key(1, dep="abc"), _key(2, dep="abc"), _key(3, dep="abc"), _key(4, dep="abc")
    cache.put(kA, b"A" * 50)  # LRU
    cache.put(kB, b"B" * 50)  # MRU
    assert cache.keys_lru_order() == [kA, kB]

    # Planner selects A (highest score, resident) and C (second score, missing); B is unselected.
    decisions = select_prefetch_candidates(
        [
            CandidateScore(image_id=1, predicted_count=10.0, encrypted_size_bytes=50, already_cached=True),
            CandidateScore(image_id=2, predicted_count=1.0, encrypted_size_bytes=50, already_cached=True),
            CandidateScore(image_id=3, predicted_count=8.0, encrypted_size_bytes=50, already_cached=False),
        ],
        capacity_bytes=100,
        prefetch_budget_bytes=100,
        require_full_history=False,
    )
    selected_ids = {d.image_id for d in decisions if d.should_cache}
    assert selected_ids == {1, 3}
    selected_keys = frozenset(_key(i, dep="abc") for i in selected_ids)

    # Execute prefetch for C protecting selected resident keys -> MUST evict B, NOT A!
    with cache.reservation_guard(kC, 50, protected_keys=selected_keys) as outcome:
        assert outcome.status == "reserved" and outcome.reservation is not None
        cache.commit_reservation(outcome.reservation, b"C" * 50)

    assert cache.contains(kA) is True
    assert cache.contains(kC) is True
    assert cache.contains(kB) is False
    assert cache.stats().used_bytes == 100

    # Reactive user miss on D (protected_keys=None) still uses standard LRU -> evicts A (oldest)!
    with cache.reservation_guard(kD, 50) as outcome_d:
        assert outcome_d.status == "reserved" and outcome_d.reservation is not None
        cache.commit_reservation(outcome_d.reservation, b"D" * 50)
    assert cache.contains(kA) is False and cache.contains(kC) is True and cache.contains(kD) is True


def test_regression_forecast_immutability_no_access_log_drift_and_no_id_substitution(
    clean_db: str, verified_forecaster, tmp_path: Path
) -> None:
    """Finding 5: existing_forecast_id uses exact frozen row despite access_log drift; blocks mutation & substitution."""
    from oracle.preparation import OracleDecisionConflictError, OraclePreparationError, prepare_forecast_and_enqueue_job

    png1 = create_synthetic_png(variant=1)
    enc1, key1 = encrypt_image(png1)
    cid1 = "bafkreiimmut1"
    cold_dir = tmp_path / "cold" / "31337" / "dep-immut"
    save_cold_copy(cold_dir, cid1, enc1)
    keys_dir = tmp_path / "keys"
    save_key(keys_dir, 1, key1)

    with get_connection(clean_db) as conn:
        insert_image(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id="dep-immut",
            registry_address=REG_ADDR,
            image_id=1,
            owner_address=OWNER_ADDR,
            title="Immut #1",
            mime_type="image/png",
            size_bytes=len(png1),
            encrypted_size_bytes=len(enc1),
            cid=cid1,
            original_hash=sha256_bytes(png1).hex(),
            cold_path=str(cold_dir / f"{cid1}.enc"),
            dataset_image_id=None,
            registered_at=datetime(2026, 9, 20, 0, 0, tzinfo=timezone.utc),
        )
        for day_offset in range(1, 8):
            record_access_log(
                conn,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id="dep-immut",
                registry_address=REG_ADDR,
                image_id=1,
                requester_address=BUYER_ADDR,
                request_type="user",
                status="success",
                source="ipfs",
                duration_ms=10,
                bytes_served=len(enc1),
                timestamp=datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc) - timedelta(days=day_offset),
            )

    cache = RAMCache(capacity_bytes=len(enc1) * 10)
    plan_res = run_cache_plan_and_prefetch(
        database_url=clean_db,
        cache=cache,
        chain_id=LOCAL_CHAIN_ID,
        deployment_id="dep-immut",
        registry_address=REG_ADDR,
        forecast_date=date(2026, 10, 5),
        mode="live_runtime",
        ipfs_cat_fn=lambda _c: enc1,
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        forecaster=verified_forecaster,
        explicit_prefetch_budget_bytes=len(enc1) * 2,
        now=datetime(2026, 10, 5, 0, 5, tzinfo=timezone.utc),
    )
    dec1 = next(d for d in plan_res.decisions if d.image_id == 1)
    assert dec1.forecast_id is not None

    # Inject 50 NEW access_log rows into 2026-10-04 AFTER Cache Planner already ran!
    with get_connection(clean_db) as conn:
        for _ in range(50):
            record_access_log(
                conn,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id="dep-immut",
                registry_address=REG_ADDR,
                image_id=1,
                requester_address=BUYER_ADDR,
                request_type="user",
                status="success",
                source="ipfs",
                duration_ms=10,
                bytes_served=len(enc1),
                timestamp=datetime(2026, 10, 4, 20, 0, tzinfo=timezone.utc),
            )

    # Enqueue oracle job using existing_forecast_id -> MUST use exact frozen features (lag1 == 1, NOT 51!).
    audit_reg = "0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0"
    with get_connection(clean_db) as conn:
        prep1 = prepare_forecast_and_enqueue_job(
            conn,
            forecaster=verified_forecaster,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id="dep-immut",
            image_registry_address=REG_ADDR,
            audit_registry_address=audit_reg,
            onchain_image_id=1,
            mode="live_runtime",
            forecast_date=date(2026, 10, 5),
            should_cache=dec1.should_cache,
            decision_source="cache_planner",
            oracle_artifacts_dir=tmp_path / "oracle_out",
            existing_forecast_id=dec1.forecast_id,
            existing_forecast_stratum=dec1.stratum,
            existing_history_metadata=dec1.history_metadata,
        )
        assert prep1.input_payload["features"]["lag1"] == 1
        assert int(prep1.job["forecast_id"]) == dec1.forecast_id

        # 1) Mutating should_cache on an already-linked forecast MUST raise StateTransitionError!
        with pytest.raises(StateTransitionError):
            update_ml_forecast_should_cache(
                conn,
                forecast_id=dec1.forecast_id,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id="dep-immut",
                registry_address=REG_ADDR,
                should_cache=not dec1.should_cache,
            )

        # 2) Passing a DIFFERENT existing_forecast_id for the same idempotency_key MUST raise OracleDecisionConflictError!
        from backend.db import save_ml_forecast
        from oracle.reports import date_to_utc_period_bounds

        p_start, p_end, _, _ = date_to_utc_period_bounds(date(2026, 10, 5))
        fc_orig = get_ml_forecast(
            conn,
            forecast_id=dec1.forecast_id,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id="dep-immut",
            registry_address=REG_ADDR,
        )
        assert fc_orig is not None
        fc_dup = save_ml_forecast(
            conn,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id="dep-immut",
            registry_address=REG_ADDR,
            image_id=1,
            model_sha256=verified_forecaster.model_sha256,
            forecast_date=date(2026, 10, 5),
            period_start=p_start,
            period_end=p_end,
            mode="live_runtime",
            feature_source=str(fc_orig["feature_source"]),
            features=fc_orig["features_json"],
            raw_prediction=float(fc_orig["raw_prediction"]),
            predicted_count=float(fc_orig["predicted_count"]),
            interval_low=float(fc_orig["interval_low"]),
            interval_high=float(fc_orig["interval_high"]),
            nominal_coverage=float(fc_orig["nominal_coverage"]),
            clipped_to_zero=bool(fc_orig["clipped_to_zero"]),
            shap_values=fc_orig["shap_values_json"],
            base_value=float(fc_orig["base_value"]),
            should_cache=dec1.should_cache,
        )
        with pytest.raises(OracleDecisionConflictError, match="silently substitute"):
            prepare_forecast_and_enqueue_job(
                conn,
                forecaster=verified_forecaster,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id="dep-immut",
                image_registry_address=REG_ADDR,
                audit_registry_address=audit_reg,
                onchain_image_id=1,
                mode="live_runtime",
                forecast_date=date(2026, 10, 5),
                should_cache=dec1.should_cache,
                decision_source="cache_planner",
                oracle_artifacts_dir=tmp_path / "oracle_out",
                existing_forecast_id=int(fc_dup["forecast_id"]),
            )

        # 3) Mismatched expected_model_sha256 MUST fail closed!
        with pytest.raises(OraclePreparationError, match="SHA-256"):
            prepare_forecast_and_enqueue_job(
                conn,
                forecaster=verified_forecaster,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id="dep-immut",
                image_registry_address=REG_ADDR,
                audit_registry_address=audit_reg,
                onchain_image_id=1,
                mode="live_runtime",
                forecast_date=date(2026, 10, 5),
                should_cache=dec1.should_cache,
                decision_source="cache_planner",
                oracle_artifacts_dir=tmp_path / "oracle_out",
                expected_model_sha256="f" * 64,
            )


def test_regression_simulator_sha256_provenance_duplicates_and_target_inconsistency(tmp_path: Path) -> None:
    """Finding 6: Simulator rejects SHA-256 tampering, duplicate rows, and inconsistent targets across models."""
    # 1) Wrong expected_test_predictions_sha256 fails closed immediately!
    with pytest.raises(SimulatorProvenanceError, match="SHA-256 provenance mismatch"):
        run_strategy_simulation(expected_test_predictions_sha256="0" * 64)

    # 2) Duplicate (model_id, date, image_id) row rejected!
    dup_csv = tmp_path / "dup.csv"
    dup_csv.write_text(
        "model_id,date,image_id,prediction,target_count\n"
        "lightgbm,2026-10-19,1,1.0,1\n"
        "lightgbm,2026-10-19,1,2.0,1\n",
        encoding="utf-8",
    )
    with pytest.raises(SimulatorProvenanceError, match="Duplicate"):
        _load_and_verify_test_predictions(dup_csv, expected_image_ids={1})

    # 3) Inconsistent target_count between two models rejected!
    bad_target_csv = tmp_path / "bad_target.csv"
    bad_target_csv.write_text(
        "model_id,date,image_id,prediction,target_count\n"
        "lightgbm,2026-10-19,1,1.0,1\n"
        "poisson,2026-10-19,1,1.0,9\n",
        encoding="utf-8",
    )
    with pytest.raises(SimulatorProvenanceError, match="Inconsistent target_count"):
        _load_and_verify_test_predictions(bad_target_csv, expected_image_ids={1})
