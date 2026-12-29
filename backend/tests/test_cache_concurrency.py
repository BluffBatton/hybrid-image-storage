"""Multi-threaded concurrency and NFR-04 reservation invariant tests for RAMCache (LAB3-08)."""

from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.cache.ram_cache import (
    CacheKey,
    CacheReservation,
    InvalidReservationError,
    RAMCache,
    SizeMismatchError,
)

REG_ADDR = "0x5fbdb2315678afecb367f032d93f642f64180aa3"


def _k(image_id: int, dep: str = "conc-dep") -> CacheKey:
    return CacheKey(chain_id=31337, deployment_id=dep, registry_address=REG_ADDR, image_id=image_id)


def test_concurrent_mixed_operations_strictly_preserve_nfr04_and_zero_reservation_leaks() -> None:
    """High-contention parallel get/put/reserve/commit/release/delete across 12 threads."""
    capacity = 10_000
    cache = RAMCache(capacity_bytes=capacity)
    sizes = {i: 700 + (i % 7) * 300 for i in range(1, 35)}  # 700..2500 B each
    errors: list[Exception] = []

    def worker(worker_idx: int) -> None:
        rng = random.Random(1000 + worker_idx)
        for step in range(80):
            img_id = rng.randint(1, 34)
            key = _k(img_id)
            sz = sizes[img_id]
            op = step % 5
            try:
                if op == 0:
                    val = cache.get(key)
                    if val is not None:
                        assert len(val) == sz
                elif op == 1:
                    cache.put(key, bytes([img_id % 251]) * sz)
                elif op == 2:
                    with cache.reservation_guard(key, sz) as outcome:
                        if outcome.status == "reserved" and outcome.reservation is not None:
                            # Simulate I/O outside lock + occasional failure/size-mismatch.
                            if step % 15 == 2:
                                raise RuntimeError("Simulated IPFS read failure")
                            if step % 20 == 7:
                                with pytest.raises(SizeMismatchError):
                                    cache.commit_reservation(outcome.reservation, b"\x01" * (sz + 13))
                            else:
                                cache.commit_reservation(outcome.reservation, bytes([img_id % 251]) * sz)
                elif op == 3:
                    cache.delete(key)
                else:
                    st = cache.stats()
                    assert st.used_bytes >= 0
                    assert st.reserved_bytes >= 0
                    assert st.used_bytes + st.reserved_bytes <= capacity
                    assert st.capacity_violations == 0
            except RuntimeError as exc:
                if "Simulated IPFS read failure" not in str(exc):
                    errors.append(exc)
            except Exception as exc:
                errors.append(exc)

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(worker, range(12)))

    assert not errors
    final = cache.stats()
    assert final.capacity_violations == 0
    assert final.reserved_bytes == 0
    assert final.active_reservations == 0
    assert final.max_total_bytes <= capacity
    assert final.used_bytes <= capacity
    assert final.used_bytes >= 0


def test_duplicate_parallel_load_same_key_fenced_and_foreign_reservation_rejected() -> None:
    """Two threads reserving the exact same key concurrently: exactly one wins, second sees in_flight."""
    cache = RAMCache(capacity_bytes=4096)
    key = _k(7)
    barrier = threading.Barrier(2)
    statuses: list[str] = []
    lock = threading.Lock()
    committed_token: list[CacheReservation] = []

    def loader() -> None:
        barrier.wait(timeout=5.0)
        with cache.reservation_guard(key, 1024) as outcome:
            with lock:
                statuses.append(outcome.status)
            if outcome.status == "reserved" and outcome.reservation is not None:
                res = outcome.reservation
                time.sleep(0.08)
                cache.commit_reservation(res, b"\x42" * 1024)
                with lock:
                    committed_token.append(res)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(loader)
        f2 = pool.submit(loader)
        f1.result()
        f2.result()

    assert sorted(statuses) == ["in_flight", "reserved"]
    assert len(committed_token) == 1
    assert cache.stats().used_bytes == 1024
    assert cache.stats().reserved_bytes == 0

    # Committing an already-committed reservation or foreign handle MUST fail!
    with pytest.raises(InvalidReservationError):
        cache.commit_reservation(committed_token[0], b"\x42" * 1024)

    foreign = CacheReservation(token="deadbeef" * 4, key=key, reserved_bytes=1024)
    with pytest.raises(InvalidReservationError):
        cache.commit_reservation(foreign, b"\x42" * 1024)

    # Active reservation with mismatched key presented to release/commit MUST raise!
    active = cache.reserve(_k(8), 512)
    assert active is not None
    forged_key = CacheReservation(token=active.token, key=_k(9), reserved_bytes=512)
    with pytest.raises(InvalidReservationError):
        cache.commit_reservation(forged_key, b"\x01" * 512)
    with pytest.raises(InvalidReservationError):
        cache.release_reservation(forged_key)

    # Double release of legitimate reservation must NOT decrement reserved_bytes twice!
    assert cache.release_reservation(active) is True
    assert cache.release_reservation(active) is False
    assert cache.stats().reserved_bytes == 0


def test_global_cache_lock_is_not_held_during_slow_io() -> None:
    """While Thread A holds a reservation and sleeps on simulated slow IPFS I/O, Thread B gets fast hits."""
    cache = RAMCache(capacity_bytes=4096)
    hot_key = _k(1)
    slow_key = _k(2)
    assert cache.put(hot_key, b"\xaa" * 512) is True

    io_started = threading.Event()
    allow_io_finish = threading.Event()

    def slow_loader() -> None:
        with cache.reservation_guard(slow_key, 1024) as outcome:
            assert outcome.status == "reserved" and outcome.reservation is not None
            io_started.set()
            # Slow external I/O happens completely outside RAMCache._lock!
            allow_io_finish.wait(timeout=5.0)
            cache.commit_reservation(outcome.reservation, b"\xbb" * 1024)

    t = threading.Thread(target=slow_loader)
    t.start()
    try:
        assert io_started.wait(timeout=2.0)
        t0 = time.perf_counter()
        for _ in range(50):
            assert cache.get(hot_key) == b"\xaa" * 512
        elapsed = time.perf_counter() - t0
        # 50 RAM hits while slow_loader is blocked must complete almost instantaneously!
        assert elapsed < 0.25
        assert cache.stats().reserved_bytes == 1024
    finally:
        allow_io_finish.set()
        t.join(timeout=5.0)

    assert cache.stats().reserved_bytes == 0
    assert cache.stats().used_bytes == 1536


def test_single_flight_two_concurrent_user_retrievals_issue_single_ipfs_fetch(tmp_path) -> None:
    """Finding 4: Two simultaneous authorized users requesting an uncached key trigger exactly 1 IPFS call."""
    from backend.cache.ram_cache import retrieve_image_with_cache
    from backend.crypto_storage import create_synthetic_png, encrypt_image, save_key, sha256_bytes

    png = create_synthetic_png(variant=1)
    orig_hash = sha256_bytes(png)
    enc, aes_key = encrypt_image(png)
    cold_dir = tmp_path / "cold"
    cold_dir.mkdir()
    keys_dir = tmp_path / "keys"
    save_key(keys_dir, 42, aes_key)

    cache = RAMCache(capacity_bytes=len(enc) * 4)
    key = _k(42, "single-flight")
    barrier = threading.Barrier(2)
    ipfs_calls = 0
    ipfs_lock = threading.Lock()

    def slow_ipfs(_cid: str) -> bytes:
        nonlocal ipfs_calls
        with ipfs_lock:
            ipfs_calls += 1
        time.sleep(0.12)
        return enc

    def fetch_user(user_addr: str):
        barrier.wait(timeout=5.0)
        return retrieve_image_with_cache(
            cache=cache,
            cache_key=key,
            user_address=user_addr,
            cold_dir=cold_dir,
            keys_dir=keys_dir,
            has_access_fn=lambda _i, _u: True,
            get_record_fn=lambda _i: {"cid": "bafkreisf42", "original_hash": orig_hash},
            ipfs_cat_fn=slow_ipfs,
            expected_encrypted_size=len(enc),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(fetch_user, "0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc")
        f2 = pool.submit(fetch_user, "0x976EA74026E726554dB657fA54763abd0C3a0aa9")
        r1, r2 = f1.result(), f2.result()

    assert ipfs_calls == 1
    assert sorted([r1.source, r2.source]) == ["ipfs", "ram_cache"]
    assert r1.plaintext == png and r2.plaintext == png
    assert cache.stats().reserved_bytes == 0

    # Also verify leader failure wakes waiter cleanly (no hang) and waiter succeeds on recovery!
    key_err = _k(43, "single-flight")
    save_key(keys_dir, 43, aes_key)
    attempt_count = 0

    def flaky_ipfs(_cid: str) -> bytes:
        nonlocal attempt_count
        with ipfs_lock:
            attempt_count += 1
            cur = attempt_count
        time.sleep(0.08)
        if cur == 1:
            raise RuntimeError("Transient IPFS error on leader")
        return enc

    barrier2 = threading.Barrier(2)

    def fetch_flaky(user_addr: str):
        barrier2.wait(timeout=5.0)
        try:
            return (
                "ok",
                retrieve_image_with_cache(
                    cache=cache,
                    cache_key=key_err,
                    user_address=user_addr,
                    cold_dir=cold_dir,
                    keys_dir=keys_dir,
                    has_access_fn=lambda _i, _u: True,
                    get_record_fn=lambda _i: {"cid": "bafkreisf43", "original_hash": orig_hash},
                    ipfs_cat_fn=flaky_ipfs,
                    expected_encrypted_size=len(enc),
                ),
            )
        except Exception as exc:
            return ("err", exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        g1 = pool.submit(fetch_flaky, "0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc")
        g2 = pool.submit(fetch_flaky, "0x976EA74026E726554dB657fA54763abd0C3a0aa9")
        outcomes = [g1.result(), g2.result()]

    assert sorted(o[0] for o in outcomes) == ["err", "ok"]
    assert cache.contains(key_err) is True
    assert cache.stats().reserved_bytes == 0

    # Oversize object (> capacity) is served safely without entering RAM cache!
    small_cache = RAMCache(capacity_bytes=len(enc) - 10)
    res_big = retrieve_image_with_cache(
        cache=small_cache,
        cache_key=_k(44, "single-flight"),
        user_address="0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc",
        cold_dir=cold_dir,
        keys_dir=keys_dir,
        has_access_fn=lambda _i, _u: True,
        get_record_fn=lambda _i: {"cid": "bafkreisf44", "original_hash": orig_hash},
        ipfs_cat_fn=lambda _c: enc,
        expected_encrypted_size=len(enc),
        load_key_fn=lambda _d, _i: aes_key,
    )
    assert res_big.source == "ipfs" and res_big.plaintext == png and res_big.cached_after_fetch is False
    assert small_cache.stats().used_bytes == 0 and small_cache.stats().reserved_bytes == 0
