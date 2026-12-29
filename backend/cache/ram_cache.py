"""Thread-safe byte-bounded encrypted LRU RAM cache and fail-closed retrieval flow (LAB3-08).

Important accounting scope note:
    ``capacity_bytes``, ``used_bytes``, and ``reserved_bytes`` strictly bound the sum of
    immutable encrypted image payloads held in the cache plus active byte reservations for
    in-flight loads (NFR-04). They do NOT measure total Python interpreter RSS (interpreter
    overhead, object headers, libraries, or request buffers).
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.crypto_storage import (
    HEADER_AAD,
    MIN_ENCRYPTED_SIZE,
    decrypt_image,
    load_cold_copy,
    load_key,
    sha256_bytes,
    verify_sha256,
)
from backend.db.queries import (
    normalize_deployment_id,
    normalize_eth_address,
    normalize_uint256,
)
from backend.image_flow import (
    AccessDeniedError,
    IntegrityMismatchError,
    StorageVerificationError,
)
from backend.ipfs_client import IpfsError


class CacheError(RuntimeError):
    """Base error for RAM cache operations."""


class InvalidReservationError(CacheError):
    """Raised when committing or releasing a foreign, unknown, or already-finalized reservation."""


class SizeMismatchError(CacheError):
    """Raised when actual fetched encrypted bytes differ from the reserved byte count."""


@dataclass(frozen=True)
class CacheKey:
    """Scope-isolated cache key (never a bare image_id)."""

    chain_id: int
    deployment_id: str
    registry_address: str
    image_id: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "chain_id", normalize_uint256(self.chain_id, "chain_id"))
        object.__setattr__(self, "deployment_id", normalize_deployment_id(self.deployment_id))
        object.__setattr__(
            self,
            "registry_address",
            normalize_eth_address(self.registry_address, "registry_address"),
        )
        object.__setattr__(self, "image_id", normalize_uint256(self.image_id, "image_id"))


@dataclass(frozen=True)
class CacheReservation:
    """Opaque handle representing an active byte reservation in RAMCache."""

    token: str
    key: CacheKey
    reserved_bytes: int


@dataclass(frozen=True)
class ReserveOutcome:
    """Detailed result of attempting to reserve bytes for loading a key."""

    status: str  # "reserved" | "already_cached" | "in_flight" | "oversize" | "insufficient_space"
    reservation: CacheReservation | None = None
    in_flight_event: threading.Event | None = None


@dataclass(frozen=True)
class CacheStats:
    """Point-in-time snapshot of RAMCache telemetry and NFR-04 invariant bounds."""

    capacity_bytes: int
    used_bytes: int
    reserved_bytes: int
    available_bytes: int
    entry_count: int
    active_reservations: int
    hits: int
    misses: int
    hit_rate: float
    evictions: int
    puts: int
    rejected_oversize: int
    reservations_committed: int
    reservations_released: int
    max_used_bytes: int
    max_total_bytes: int
    capacity_violations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "capacity_bytes": self.capacity_bytes,
            "used_bytes": self.used_bytes,
            "reserved_bytes": self.reserved_bytes,
            "available_bytes": self.available_bytes,
            "entry_count": self.entry_count,
            "active_reservations": self.active_reservations,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": self.hit_rate,
            "evictions": self.evictions,
            "puts": self.puts,
            "rejected_oversize": self.rejected_oversize,
            "reservations_committed": self.reservations_committed,
            "reservations_released": self.reservations_released,
            "max_used_bytes": self.max_used_bytes,
            "max_total_bytes": self.max_total_bytes,
            "capacity_violations": self.capacity_violations,
        }


class RAMCache:
    """In-process, thread-safe, byte-bounded LRU cache for immutable encrypted image bytes.

    Hard invariant (NFR-04) verified under ``self._lock`` after every state mutation:
        ``used_bytes >= 0``, ``reserved_bytes >= 0``,
        ``used_bytes + reserved_bytes <= capacity_bytes``.

    The lock is NEVER held during slow IPFS or filesystem I/O: callers acquire a
    reservation under the lock, perform I/O outside the lock, and then commit or
    release the reservation inside a ``try / finally`` block.
    """

    def __init__(self, capacity_bytes: int) -> None:
        if isinstance(capacity_bytes, bool) or not isinstance(capacity_bytes, int) or capacity_bytes <= 0:
            raise ValueError(f"capacity_bytes must be a positive integer, got {capacity_bytes!r}")
        self._capacity_bytes: int = capacity_bytes
        self._lock = threading.Lock()
        self._entries: OrderedDict[CacheKey, bytes] = OrderedDict()
        self._reservations: dict[str, CacheReservation] = {}
        self._in_flight_keys: dict[CacheKey, str] = {}
        self._in_flight_events: dict[CacheKey, threading.Event] = {}
        self._unreserved_flights: dict[CacheKey, threading.Event] = {}

        self._used_bytes: int = 0
        self._reserved_bytes: int = 0
        self._hits: int = 0
        self._misses: int = 0
        self._evictions: int = 0
        self._puts: int = 0
        self._rejected_oversize: int = 0
        self._reservations_committed: int = 0
        self._reservations_released: int = 0
        self._max_used_bytes: int = 0
        self._max_total_bytes: int = 0
        self._capacity_violations: int = 0

    @property
    def capacity_bytes(self) -> int:
        return self._capacity_bytes

    def _check_and_record_invariants_locked(self) -> None:
        total = self._used_bytes + self._reserved_bytes
        if self._used_bytes > self._max_used_bytes:
            self._max_used_bytes = self._used_bytes
        if total > self._max_total_bytes:
            self._max_total_bytes = total
        if self._used_bytes < 0 or self._reserved_bytes < 0 or total > self._capacity_bytes:
            self._capacity_violations += 1
            raise AssertionError(
                f"RAMCache NFR-04 invariant violated: used={self._used_bytes}, "
                f"reserved={self._reserved_bytes}, capacity={self._capacity_bytes}"
            )

    def _evict_for_space_locked(
        self,
        required_free_bytes: int,
        *,
        protected_keys: Collection[CacheKey] | None = None,
    ) -> bool:
        """Evict LRU ready entries (skipping protected_keys) until required_free_bytes are free."""
        if required_free_bytes <= 0:
            return True
        if self._reserved_bytes + required_free_bytes > self._capacity_bytes:
            return False

        protected_set: frozenset[CacheKey] = frozenset(protected_keys) if protected_keys else frozenset()
        protected_size = sum(len(self._entries[k]) for k in protected_set if k in self._entries)
        evictable_bytes = self._used_bytes - protected_size
        free_now = self._capacity_bytes - (self._used_bytes + self._reserved_bytes)
        if free_now + evictable_bytes < required_free_bytes:
            return False

        while (self._capacity_bytes - (self._used_bytes + self._reserved_bytes)) < required_free_bytes:
            victim_key = None
            for candidate_key in self._entries:
                if candidate_key not in protected_set:
                    victim_key = candidate_key
                    break
            if victim_key is None:
                return False
            victim_bytes = self._entries.pop(victim_key)
            self._used_bytes -= len(victim_bytes)
            self._evictions += 1

        self._check_and_record_invariants_locked()
        return True

    def get(self, key: CacheKey) -> bytes | None:
        """Return cached encrypted bytes and promote key to MRU, or None on miss."""
        if not isinstance(key, CacheKey):
            raise TypeError("key must be a CacheKey")
        with self._lock:
            payload = self._entries.get(key)
            if payload is None:
                self._misses += 1
                return None
            self._entries.move_to_end(key, last=True)
            self._hits += 1
            return payload

    def contains(self, key: CacheKey) -> bool:
        """Check whether key is currently resident without modifying LRU order or hit/miss stats."""
        if not isinstance(key, CacheKey):
            raise TypeError("key must be a CacheKey")
        with self._lock:
            return key in self._entries

    def put(self, key: CacheKey, encrypted_bytes: bytes) -> bool:
        """Insert or replace immutable encrypted bytes, enforcing LRU eviction and capacity invariant.

        Returns False if the object exceeds capacity_bytes, if an active reservation owns the key,
        or if active reservations leave insufficient evictable space.
        """
        if not isinstance(key, CacheKey):
            raise TypeError("key must be a CacheKey")
        if not isinstance(encrypted_bytes, (bytes, bytearray, memoryview)):
            raise TypeError("encrypted_bytes must be bytes")
        data = bytes(encrypted_bytes)
        size = len(data)
        if size <= 0:
            raise ValueError("encrypted_bytes must not be empty")

        with self._lock:
            if size > self._capacity_bytes:
                self._rejected_oversize += 1
                self._check_and_record_invariants_locked()
                return False
            if key in self._in_flight_keys:
                # Never race against an active reserved loader for the same key.
                return False

            existing = self._entries.get(key)
            old_size = len(existing) if existing is not None else 0
            delta = size - old_size

            if delta > 0 and not self._evict_for_space_locked(delta, protected_keys=(key,)):
                self._check_and_record_invariants_locked()
                return False

            self._entries[key] = data
            self._entries.move_to_end(key, last=True)
            self._used_bytes += delta
            self._puts += 1
            self._check_and_record_invariants_locked()
            return True

    def try_reserve(
        self,
        key: CacheKey,
        expected_bytes: int,
        *,
        allow_if_cached: bool = False,
        protected_keys: Collection[CacheKey] | None = None,
    ) -> ReserveOutcome:
        """Atomically reserve full expected_bytes before slow I/O, preventing duplicate concurrent loads.

        Always reserves the full ``expected_bytes`` so that ``used_bytes + reserved_bytes <= capacity_bytes``
        holds strictly before any existing entry is replaced upon commit. When ``protected_keys`` is passed
        (during predictive plan execution), LRU eviction skips those resident selected keys whenever
        unselected eviction candidates can satisfy the space requirement.
        """
        if not isinstance(key, CacheKey):
            raise TypeError("key must be a CacheKey")
        if isinstance(expected_bytes, bool) or not isinstance(expected_bytes, int) or expected_bytes <= 0:
            raise ValueError(f"expected_bytes must be a positive integer, got {expected_bytes!r}")

        with self._lock:
            if expected_bytes > self._capacity_bytes:
                self._rejected_oversize += 1
                self._check_and_record_invariants_locked()
                return ReserveOutcome(status="oversize", reservation=None)

            if key in self._in_flight_keys:
                return ReserveOutcome(
                    status="in_flight",
                    reservation=None,
                    in_flight_event=self._in_flight_events.get(key),
                )

            if not allow_if_cached and key in self._entries:
                return ReserveOutcome(status="already_cached", reservation=None)

            if not self._evict_for_space_locked(expected_bytes, protected_keys=protected_keys):
                self._check_and_record_invariants_locked()
                return ReserveOutcome(status="insufficient_space", reservation=None)

            token = secrets.token_hex(16)
            reservation = CacheReservation(token=token, key=key, reserved_bytes=expected_bytes)
            self._reservations[token] = reservation
            self._in_flight_keys[key] = token
            self._in_flight_events[key] = threading.Event()
            self._reserved_bytes += expected_bytes
            self._check_and_record_invariants_locked()
            return ReserveOutcome(status="reserved", reservation=reservation)

    def reserve(
        self,
        key: CacheKey,
        expected_bytes: int,
        *,
        protected_keys: Collection[CacheKey] | None = None,
    ) -> CacheReservation | None:
        """Convenience wrapper around try_reserve returning CacheReservation or None."""
        return self.try_reserve(key, expected_bytes, protected_keys=protected_keys).reservation

    def commit_reservation(self, reservation: CacheReservation, encrypted_bytes: bytes) -> bool:
        """Finalize an active reservation with exact-size encrypted bytes and store them as MRU.

        Raises:
            InvalidReservationError: if reservation is unknown, foreign, or already finalized/released.
            SizeMismatchError: if len(encrypted_bytes) != reservation.reserved_bytes (reservation is
                atomically released and any single-flight waiters are woken so no bytes or waiters leak).
        """
        if not isinstance(reservation, CacheReservation):
            raise TypeError("reservation must be a CacheReservation")
        if not isinstance(encrypted_bytes, (bytes, bytearray, memoryview)):
            raise TypeError("encrypted_bytes must be bytes")
        data = bytes(encrypted_bytes)
        actual_size = len(data)
        wake_event: threading.Event | None = None

        try:
            with self._lock:
                active = self._reservations.get(reservation.token)
                if active is None or active.key != reservation.key or active.reserved_bytes != reservation.reserved_bytes:
                    raise InvalidReservationError(
                        f"Cannot commit unknown, foreign, or already-finalized reservation for {reservation.key}"
                    )

                # Always detach reservation atomically whether size matches or mismatches (zero leak).
                self._reservations.pop(reservation.token)
                if self._in_flight_keys.get(reservation.key) == reservation.token:
                    self._in_flight_keys.pop(reservation.key)
                    wake_event = self._in_flight_events.pop(reservation.key, None)
                self._reserved_bytes -= active.reserved_bytes

                if actual_size <= 0 or actual_size != active.reserved_bytes:
                    self._reservations_released += 1
                    self._check_and_record_invariants_locked()
                    raise SizeMismatchError(
                        f"Fetched encrypted payload size ({actual_size} B) does not match "
                        f"reserved size ({active.reserved_bytes} B) for image #{reservation.key.image_id}"
                    )

                old_bytes = self._entries.get(reservation.key)
                old_size = len(old_bytes) if old_bytes is not None else 0
                self._entries[reservation.key] = data
                self._entries.move_to_end(reservation.key, last=True)
                self._used_bytes += actual_size - old_size
                self._puts += 1
                self._reservations_committed += 1
                self._check_and_record_invariants_locked()
                return True
        finally:
            if wake_event is not None:
                wake_event.set()

    def release_reservation(self, reservation: CacheReservation) -> bool:
        """Cancel an active reservation, return its reserved bytes, and wake single-flight waiters.

        Idempotent for an already-released/committed reservation of the same handle (returns False,
        never double-decrements reserved_bytes). Raises InvalidReservationError if a live token is
        presented with a mismatched key.
        """
        if not isinstance(reservation, CacheReservation):
            raise TypeError("reservation must be a CacheReservation")
        wake_event: threading.Event | None = None
        try:
            with self._lock:
                active = self._reservations.get(reservation.token)
                if active is None:
                    return False
                if active.key != reservation.key or active.reserved_bytes != reservation.reserved_bytes:
                    raise InvalidReservationError("Reservation token does not match presented key/size")
                self._reservations.pop(reservation.token)
                if self._in_flight_keys.get(reservation.key) == reservation.token:
                    self._in_flight_keys.pop(reservation.key)
                    wake_event = self._in_flight_events.pop(reservation.key, None)
                self._reserved_bytes -= active.reserved_bytes
                self._reservations_released += 1
                self._check_and_record_invariants_locked()
                return True
        finally:
            if wake_event is not None:
                wake_event.set()

    def wait_for_in_flight(self, outcome: ReserveOutcome, *, timeout: float | None = 30.0) -> bool:
        """Wait OUTSIDE self._lock until the leader for an in_flight reservation finishes."""
        if outcome.in_flight_event is None:
            return False
        return outcome.in_flight_event.wait(timeout=timeout)

    def acquire_or_wait_unreserved_flight(self, key: CacheKey) -> tuple[bool, threading.Event]:
        """Minimal single-flight coordination for retrievals when expected_encrypted_size is unknown.

        Returns ``(is_leader, event)``. If ``is_leader`` is True, caller MUST invoke
        ``finish_unreserved_flight(key, event)`` in a ``finally`` block. If False, caller
        should wait on ``event`` OUTSIDE ``self._lock``.
        """
        with self._lock:
            existing = self._in_flight_events.get(key) or self._unreserved_flights.get(key)
            if existing is not None:
                return False, existing
            ev = threading.Event()
            self._unreserved_flights[key] = ev
            return True, ev

    def finish_unreserved_flight(self, key: CacheKey, event: threading.Event) -> None:
        """Release an unreserved single-flight slot and wake all waiting callers."""
        try:
            with self._lock:
                if self._unreserved_flights.get(key) is event:
                    self._unreserved_flights.pop(key)
        finally:
            event.set()

    @contextmanager
    def reservation_guard(
        self,
        key: CacheKey,
        expected_bytes: int,
        *,
        allow_if_cached: bool = False,
        protected_keys: Collection[CacheKey] | None = None,
    ) -> Iterator[ReserveOutcome]:
        """Context manager guaranteeing reservation release via try/finally if not committed."""
        outcome = self.try_reserve(
            key,
            expected_bytes,
            allow_if_cached=allow_if_cached,
            protected_keys=protected_keys,
        )
        try:
            yield outcome
        finally:
            if outcome.reservation is not None:
                self.release_reservation(outcome.reservation)

    def delete(self, key: CacheKey) -> bool:
        """Remove a cached entry (does not cancel active reservations)."""
        if not isinstance(key, CacheKey):
            raise TypeError("key must be a CacheKey")
        with self._lock:
            removed = self._entries.pop(key, None)
            if removed is None:
                return False
            self._used_bytes -= len(removed)
            self._check_and_record_invariants_locked()
            return True

    def clear(self) -> int:
        """Evict all ready entries while preserving active reservations cleanly. Returns removed count."""
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            self._used_bytes = 0
            self._check_and_record_invariants_locked()
            return count

    def keys_lru_order(self) -> list[CacheKey]:
        """Return cached keys from least-recently-used (index 0) to most-recently-used (last)."""
        with self._lock:
            return list(self._entries.keys())

    def stats(self) -> CacheStats:
        """Return a thread-safe snapshot of cache statistics and NFR-04 bounds."""
        with self._lock:
            lookups = self._hits + self._misses
            hit_rate = (self._hits / lookups) if lookups > 0 else 0.0
            return CacheStats(
                capacity_bytes=self._capacity_bytes,
                used_bytes=self._used_bytes,
                reserved_bytes=self._reserved_bytes,
                available_bytes=self._capacity_bytes - (self._used_bytes + self._reserved_bytes),
                entry_count=len(self._entries),
                active_reservations=len(self._reservations),
                hits=self._hits,
                misses=self._misses,
                hit_rate=hit_rate,
                evictions=self._evictions,
                puts=self._puts,
                rejected_oversize=self._rejected_oversize,
                reservations_committed=self._reservations_committed,
                reservations_released=self._reservations_released,
                max_used_bytes=self._max_used_bytes,
                max_total_bytes=self._max_total_bytes,
                capacity_violations=self._capacity_violations,
            )


@dataclass(frozen=True)
class CachedRetrievalResult:
    """Result of fail-closed image retrieval across RAM Cache -> IPFS -> Cold Storage."""

    image_id: int
    source: str  # "ram_cache" | "ipfs" | "cold_storage"
    expected_hash_hex: str
    computed_hash_hex: str
    plaintext: bytes
    encrypted_size_bytes: int
    cached_after_fetch: bool
    duration_ms: int


def _verify_and_decrypt_cached(
    cache: RAMCache,
    cache_key: CacheKey,
    cached_encrypted: bytes,
    aes_key: bytes,
    expected_hash: bytes,
    t_start: float,
) -> CachedRetrievalResult:
    image_id = cache_key.image_id
    if len(cached_encrypted) <= MIN_ENCRYPTED_SIZE or not cached_encrypted.startswith(HEADER_AAD):
        cache.delete(cache_key)
        raise IntegrityMismatchError(
            f"Cached encrypted blob for image {image_id} failed HIMG header validation and was evicted"
        )
    try:
        plaintext = decrypt_image(cached_encrypted, aes_key)
    except Exception as exc:
        cache.delete(cache_key)
        raise IntegrityMismatchError(
            f"Cached encrypted blob for image {image_id} failed AES-256-GCM verification: {exc}"
        ) from exc

    computed_hash = sha256_bytes(plaintext)
    if not verify_sha256(plaintext, expected_hash):
        cache.delete(cache_key)
        raise IntegrityMismatchError(
            f"Cached SHA-256 mismatch for image {image_id}: expected 0x{expected_hash.hex()}, "
            f"got 0x{computed_hash.hex()}"
        )
    elapsed_ms = max(0, int(round((time.perf_counter() - t_start) * 1000.0)))
    return CachedRetrievalResult(
        image_id=image_id,
        source="ram_cache",
        expected_hash_hex="0x" + expected_hash.hex(),
        computed_hash_hex="0x" + computed_hash.hex(),
        plaintext=plaintext,
        encrypted_size_bytes=len(cached_encrypted),
        cached_after_fetch=True,
        duration_ms=elapsed_ms,
    )


def retrieve_image_with_cache(
    *,
    cache: RAMCache,
    cache_key: CacheKey,
    user_address: str,
    cold_dir: Path,
    keys_dir: Path,
    has_access_fn: Callable[[int, str], bool],
    get_record_fn: Callable[[int], Mapping[str, Any]],
    ipfs_cat_fn: Callable[[str], bytes],
    expected_encrypted_size: int | None = None,
    load_key_fn: Callable[[Path, int], bytes] = load_key,
    in_flight_wait_timeout: float = 30.0,
) -> CachedRetrievalResult:
    """Fail-closed retrieval: hasAccess FIRST -> RAM Cache (with single-flight) -> IPFS -> Cold -> decrypt + SHA-256.

    Security & concurrency invariants:
    - Access check runs BEFORE every delivery, including RAM cache hits.
    - RAM cache holds ONLY encrypted bytes (never plaintext or AES keys).
    - Corrupted ciphertext or SHA-256 mismatch is rejected and NEVER committed to RAM cache.
    - Concurrent misses for the same CacheKey coalesce via single-flight without holding the global
      cache lock during I/O or waiting.
    - Objects exceeding capacity_bytes are served safely without entering RAM cache.
    """
    t_start = time.perf_counter()
    image_id = cache_key.image_id

    # 1. Fail-closed authorization check BEFORE reading RAM cache or any storage layer!
    try:
        allowed = bool(has_access_fn(image_id, user_address))
    except Exception as exc:
        raise AccessDeniedError(
            f"Access check failed (fail-closed) for image {image_id} and user {user_address}: {exc}"
        ) from exc
    if not allowed:
        raise AccessDeniedError(f"User {user_address} does not have active access to image {image_id}")

    # 2. Read authoritative on-chain record (CID + originalHash).
    record = get_record_fn(image_id)
    cid = str(record["cid"])
    expected_hash = bytes(record["original_hash"])
    aes_key = load_key_fn(keys_dir, image_id)

    # 3. Try RAM Cache first.
    cached_encrypted = cache.get(cache_key)
    if cached_encrypted is not None:
        return _verify_and_decrypt_cached(cache, cache_key, cached_encrypted, aes_key, expected_hash, t_start)

    # 4. Cache miss: coordinate single-flight per CacheKey so concurrent callers coalesce on one fetch.
    reservation: CacheReservation | None = None
    unreserved_flight_ev: threading.Event | None = None
    bypass_cache_oversize = False

    if expected_encrypted_size is not None and expected_encrypted_size > 0:
        for _attempt in range(3):
            outcome = cache.try_reserve(cache_key, expected_encrypted_size)
            if outcome.status == "reserved":
                reservation = outcome.reservation
                break
            if outcome.status == "already_cached":
                cached_encrypted = cache.get(cache_key)
                if cached_encrypted is not None:
                    return _verify_and_decrypt_cached(
                        cache, cache_key, cached_encrypted, aes_key, expected_hash, t_start
                    )
                continue
            if outcome.status == "in_flight":
                # Wait OUTSIDE global cache lock for the active loader to finish (success or error).
                cache.wait_for_in_flight(outcome, timeout=in_flight_wait_timeout)
                cached_encrypted = cache.get(cache_key)
                if cached_encrypted is not None:
                    return _verify_and_decrypt_cached(
                        cache, cache_key, cached_encrypted, aes_key, expected_hash, t_start
                    )
                # Leader failed or entry was evicted; retry once to become the new leader.
                continue
            if outcome.status == "oversize":
                bypass_cache_oversize = True
                break
            # insufficient_space: serve directly without blocking or violating NFR-04.
            break
    else:
        for _attempt in range(3):
            is_leader, ev = cache.acquire_or_wait_unreserved_flight(cache_key)
            if is_leader:
                unreserved_flight_ev = ev
                break
            ev.wait(timeout=in_flight_wait_timeout)
            cached_encrypted = cache.get(cache_key)
            if cached_encrypted is not None:
                return _verify_and_decrypt_cached(
                    cache, cache_key, cached_encrypted, aes_key, expected_hash, t_start
                )

    try:
        try:
            encrypted_bytes = ipfs_cat_fn(cid)
            source = "ipfs"
        except (IpfsError, Exception) as ipfs_exc:
            try:
                encrypted_bytes = load_cold_copy(cold_dir, cid)
                source = "cold_storage"
            except Exception as cold_exc:
                raise StorageVerificationError(
                    f"Failed to retrieve image {image_id} (cid={cid}) from IPFS ({ipfs_exc}) "
                    f"and cold storage ({cold_exc})"
                ) from cold_exc

        if len(encrypted_bytes) <= MIN_ENCRYPTED_SIZE or not encrypted_bytes.startswith(HEADER_AAD):
            raise IntegrityMismatchError(
                f"Fetched encrypted blob for image {image_id} (source={source}) failed HIMG header validation"
            )

        try:
            plaintext = decrypt_image(encrypted_bytes, aes_key)
        except Exception as exc:
            raise IntegrityMismatchError(
                f"AES-256-GCM decryption failed for image {image_id} (source={source}): {exc}"
            ) from exc

        computed_hash = sha256_bytes(plaintext)
        if not verify_sha256(plaintext, expected_hash):
            raise IntegrityMismatchError(
                f"SHA-256 mismatch for image {image_id}: expected 0x{expected_hash.hex()}, "
                f"got 0x{computed_hash.hex()}"
            )

        # 5. Populate RAM cache ONLY after authenticated decryption + SHA-256 verification succeeded!
        cached_after = False
        if reservation is not None:
            if len(encrypted_bytes) == reservation.reserved_bytes:
                cached_after = cache.commit_reservation(reservation, encrypted_bytes)
                reservation = None
            else:
                # Size differed from expected catalog size: release reservation cleanly & wake waiters.
                cache.release_reservation(reservation)
                reservation = None
                raise SizeMismatchError(
                    f"Fetched encrypted size ({len(encrypted_bytes)} B) != expected ({expected_encrypted_size} B) "
                    f"for image {image_id}"
                )
        elif not bypass_cache_oversize and len(encrypted_bytes) <= cache.capacity_bytes:
            cached_after = cache.put(cache_key, encrypted_bytes)

        elapsed_ms = max(0, int(round((time.perf_counter() - t_start) * 1000.0)))
        return CachedRetrievalResult(
            image_id=image_id,
            source=source,
            expected_hash_hex="0x" + expected_hash.hex(),
            computed_hash_hex="0x" + computed_hash.hex(),
            plaintext=plaintext,
            encrypted_size_bytes=len(encrypted_bytes),
            cached_after_fetch=cached_after,
            duration_ms=elapsed_ms,
        )
    finally:
        if reservation is not None:
            cache.release_reservation(reservation)
        if unreserved_flight_ev is not None:
            cache.finish_unreserved_flight(cache_key, unreserved_flight_ev)
