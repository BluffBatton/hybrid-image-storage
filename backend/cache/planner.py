"""Predictive ML Cache Planner, sequential prefetch execution, LRU fallback, and Oracle link (LAB3-08).

Locked ranking & selection algorithm (fixed BEFORE running the Strategy Simulator on TEST):
1. Load verified frozen LightGBM lgbm_11 (SHA-256 d63a6041...) via ml/persistence.py.
   On any model integrity/availability/inference failure, fall back gracefully to reactive LRU,
   record fallback_mode=True + fallback_reason in cache_plans, never invent fake forecasts,
   and never publish fake audits to blockchain.
2. Compute planned daily prefetch budget strictly from completed past user traffic
   (NFR-03: <= 20% of user-served bytes, capped by capacity_bytes) or explicit caller budget;
   when no completed history and no explicit budget exist, use conservative budget = 0.
3. Rank eligible candidates (predicted_count > 0, encrypted_size_bytes <= capacity_bytes,
   full 7-day history in live_runtime when require_full_history=True) by utility density:
       score = predicted_count / encrypted_size_bytes
   with deterministic tie-breaking: (-score, -predicted_count, encrypted_size_bytes, image_id).
4. Greedily select candidates within capacity_bytes and remaining prefetch_budget_bytes
   (already-cached images preserve residency without spending prefetch transfer budget).
5. Record explicit should_cache (True/False) on each ml_forecasts row, execute sequential
   prefetch transfers via RAMCache reservations (IPFS -> Cold Storage fallback), log every
   transfer to access_log with request_type='prefetch' (strictly excluded from ML features),
   and persist cache_plans.items_json.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import struct
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import psycopg

from backend.cache.ram_cache import CacheKey, RAMCache, SizeMismatchError
from backend.crypto_storage import (
    HEADER_AAD,
    MIN_ENCRYPTED_SIZE,
    decrypt_image,
    load_cold_copy,
    load_key,
    verify_sha256,
)
from backend.db import (
    build_live_ml_features,
    get_completed_user_served_bytes,
    get_connection,
    get_daily_prefetch_budget_usage,
    list_images,
    list_ml_forecasts,
    record_access_log,
    save_cache_plan,
    save_ml_forecast,
    update_ml_forecast_should_cache,
)
from backend.db.queries import (
    normalize_deployment_id,
    normalize_eth_address,
    normalize_sha256_hex,
    normalize_uint256,
)
from backend.image_flow import IntegrityMismatchError
from backend.ipfs_client import IpfsError
from ml.config import DEFAULT_ARTIFACTS_DIR, DEFAULT_TRUSTED_MANIFEST_PATH, REPO_ROOT
from ml.inference import DemandForecaster
from oracle.preparation import (
    DEFAULT_DATASET_FEATURES_CSV,
    EXPECTED_PRODUCTION_MODEL_SHA256,
    PreparedForecastJob,
    extract_synthetic_demo_features,
    load_verified_oracle_forecaster,
)
from oracle.reports import date_to_utc_period_bounds
from oracle.service import OracleService, ProcessJobResult

LOGGER = logging.getLogger("hybrid_storage.cache.planner")

DEFAULT_NFR03_MAX_PREFETCH_RATIO = 0.20
DEFAULT_TRAFFIC_LOOKBACK_DAYS = 7


class CachePlannerError(RuntimeError):
    """Raised on invalid planner configuration or scope violations."""


@dataclass(frozen=True)
class CandidateScore:
    """Single scored candidate for greedy density-based prefetch selection."""

    image_id: int
    predicted_count: float
    encrypted_size_bytes: int
    already_cached: bool
    has_full_history: bool = True
    forecast_id: int | None = None
    cid: str | None = None
    cold_path: str | None = None
    original_hash: str | None = None
    dataset_image_id: int | None = None
    stratum: str | None = None

    @property
    def score(self) -> float:
        if self.encrypted_size_bytes <= 0 or self.predicted_count <= 0.0:
            return 0.0
        return float(self.predicted_count) / float(self.encrypted_size_bytes)


@dataclass(frozen=True)
class PlannedCandidateDecision:
    """Deterministic Cache Planner decision for a single candidate image."""

    image_id: int
    forecast_id: int | None
    predicted_count: float
    encrypted_size_bytes: int
    score: float
    should_cache: bool
    action: str  # "prefetch" | "skip_already_cached" | "skip_not_selected"
    reason: str
    already_cached: bool
    has_full_history: bool
    cid: str | None = None
    cold_path: str | None = None
    original_hash: str | None = None
    dataset_image_id: int | None = None
    stratum: str | None = None
    history_metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class CachePlanExecutionResult:
    """Full result of planning, persisting, and executing a Cache Planner run."""

    plan_row: dict[str, Any]
    mode: str
    forecast_date: date
    model_sha256: str | None
    fallback_mode: bool
    fallback_reason: str | None
    capacity_bytes: int
    planned_prefetch_budget_bytes: int
    budget_source: str
    trailing_avg_daily_user_bytes: float
    actual_prefetch_bytes_transferred: int
    actual_prefetch_bytes_cached: int
    decisions: tuple[PlannedCandidateDecision, ...]
    items: tuple[dict[str, Any], ...]
    daily_budget_cap_bytes: int = 0
    daily_budget_previously_consumed_bytes: int = 0
    actual_prefetch_bytes_charged: int = 0


def compute_planned_prefetch_budget_bytes(
    *,
    capacity_bytes: int,
    trailing_avg_daily_user_bytes: float,
    max_prefetch_ratio: float = DEFAULT_NFR03_MAX_PREFETCH_RATIO,
    explicit_budget_bytes: int | None = None,
) -> tuple[int, str]:
    """Compute leakage-free planned daily prefetch budget in bytes (<= capacity_bytes).

    NFR-03 grounds prefetch overhead in *user-served bytes* (<= 20% of user-served bytes),
    NOT 20% of RAM cache capacity. When using historical user traffic, the planned budget is
    ``min(floor(max_prefetch_ratio * trailing_avg_daily_user_bytes), capacity_bytes)``.
    If no completed history exists and no explicit budget is given, returns 0 conservatively.
    """
    if isinstance(capacity_bytes, bool) or not isinstance(capacity_bytes, int) or capacity_bytes <= 0:
        raise CachePlannerError("capacity_bytes must be a positive integer")
    if not math.isfinite(max_prefetch_ratio) or not (0.0 <= max_prefetch_ratio <= 1.0):
        raise CachePlannerError("max_prefetch_ratio must be finite in [0.0, 1.0]")

    if explicit_budget_bytes is not None:
        if isinstance(explicit_budget_bytes, bool) or not isinstance(explicit_budget_bytes, int) or explicit_budget_bytes < 0:
            raise CachePlannerError("explicit_budget_bytes must be a non-negative integer")
        return min(explicit_budget_bytes, capacity_bytes), "explicit_budget"

    if not math.isfinite(trailing_avg_daily_user_bytes) or trailing_avg_daily_user_bytes <= 0.0:
        return 0, "conservative_no_history"

    raw_budget = int(math.floor(max_prefetch_ratio * trailing_avg_daily_user_bytes))
    return min(max(0, raw_budget), capacity_bytes), "trailing_completed_user_traffic"


def select_prefetch_candidates(
    candidates: Sequence[CandidateScore],
    *,
    capacity_bytes: int,
    prefetch_budget_bytes: int,
    require_full_history: bool = True,
) -> list[PlannedCandidateDecision]:
    """Pure, deterministic density-based Cache Planner selection (shared by Planner & Simulator).

    Rules (locked BEFORE evaluating on TEST):
    - Exclude candidates with predicted_count <= 0, invalid/oversize encrypted_size_bytes,
      or incomplete history (when require_full_history=True).
    - Sort eligible candidates by:
          (-score, -predicted_count, encrypted_size_bytes, image_id)
      where score = predicted_count / encrypted_size_bytes.
    - Greedily admit within total capacity_bytes and remaining prefetch_budget_bytes;
      already-cached items count toward planned residency without consuming transfer budget.
    """
    if capacity_bytes <= 0:
        raise CachePlannerError("capacity_bytes must be > 0")
    if prefetch_budget_bytes < 0:
        raise CachePlannerError("prefetch_budget_bytes must be >= 0")

    eligible: list[CandidateScore] = []
    ineligible_decisions: list[PlannedCandidateDecision] = []

    for c in candidates:
        if not math.isfinite(c.predicted_count) or c.predicted_count <= 0.0:
            ineligible_decisions.append(
                PlannedCandidateDecision(
                    image_id=c.image_id,
                    forecast_id=c.forecast_id,
                    predicted_count=max(0.0, float(c.predicted_count)) if math.isfinite(c.predicted_count) else 0.0,
                    encrypted_size_bytes=c.encrypted_size_bytes,
                    score=0.0,
                    should_cache=False,
                    action="skip_not_selected",
                    reason="zero_predicted_demand",
                    already_cached=c.already_cached,
                    has_full_history=c.has_full_history,
                    cid=c.cid,
                    cold_path=c.cold_path,
                    original_hash=c.original_hash,
                    dataset_image_id=c.dataset_image_id,
                    stratum=c.stratum,
                )
            )
            continue
        if c.encrypted_size_bytes <= 0 or c.encrypted_size_bytes > capacity_bytes:
            ineligible_decisions.append(
                PlannedCandidateDecision(
                    image_id=c.image_id,
                    forecast_id=c.forecast_id,
                    predicted_count=float(c.predicted_count),
                    encrypted_size_bytes=c.encrypted_size_bytes,
                    score=0.0,
                    should_cache=False,
                    action="skip_not_selected",
                    reason="oversize_gt_capacity",
                    already_cached=c.already_cached,
                    has_full_history=c.has_full_history,
                    cid=c.cid,
                    cold_path=c.cold_path,
                    original_hash=c.original_hash,
                    dataset_image_id=c.dataset_image_id,
                    stratum=c.stratum,
                )
            )
            continue
        if require_full_history and not c.has_full_history:
            ineligible_decisions.append(
                PlannedCandidateDecision(
                    image_id=c.image_id,
                    forecast_id=c.forecast_id,
                    predicted_count=float(c.predicted_count),
                    encrypted_size_bytes=c.encrypted_size_bytes,
                    score=c.score,
                    should_cache=False,
                    action="skip_not_selected",
                    reason="cold_start_insufficient_history",
                    already_cached=c.already_cached,
                    has_full_history=c.has_full_history,
                    cid=c.cid,
                    cold_path=c.cold_path,
                    original_hash=c.original_hash,
                    dataset_image_id=c.dataset_image_id,
                    stratum=c.stratum,
                )
            )
            continue
        eligible.append(c)

    # Deterministic utility-density ordering with strict tie-breaking.
    eligible.sort(
        key=lambda c: (
            -c.score,
            -float(c.predicted_count),
            int(c.encrypted_size_bytes),
            int(c.image_id),
        )
    )

    planned_residency_bytes = 0
    remaining_prefetch_budget = min(prefetch_budget_bytes, capacity_bytes)
    decisions: list[PlannedCandidateDecision] = []

    for c in eligible:
        if planned_residency_bytes + c.encrypted_size_bytes > capacity_bytes:
            decisions.append(
                PlannedCandidateDecision(
                    image_id=c.image_id,
                    forecast_id=c.forecast_id,
                    predicted_count=float(c.predicted_count),
                    encrypted_size_bytes=c.encrypted_size_bytes,
                    score=c.score,
                    should_cache=False,
                    action="skip_not_selected",
                    reason="exceeds_capacity",
                    already_cached=c.already_cached,
                    has_full_history=c.has_full_history,
                    cid=c.cid,
                    cold_path=c.cold_path,
                    original_hash=c.original_hash,
                    dataset_image_id=c.dataset_image_id,
                    stratum=c.stratum,
                )
            )
            continue

        if c.already_cached:
            planned_residency_bytes += c.encrypted_size_bytes
            decisions.append(
                PlannedCandidateDecision(
                    image_id=c.image_id,
                    forecast_id=c.forecast_id,
                    predicted_count=float(c.predicted_count),
                    encrypted_size_bytes=c.encrypted_size_bytes,
                    score=c.score,
                    should_cache=True,
                    action="skip_already_cached",
                    reason="already_in_ram_cache",
                    already_cached=True,
                    has_full_history=c.has_full_history,
                    cid=c.cid,
                    cold_path=c.cold_path,
                    original_hash=c.original_hash,
                    dataset_image_id=c.dataset_image_id,
                    stratum=c.stratum,
                )
            )
            continue

        if c.encrypted_size_bytes <= remaining_prefetch_budget:
            planned_residency_bytes += c.encrypted_size_bytes
            remaining_prefetch_budget -= c.encrypted_size_bytes
            decisions.append(
                PlannedCandidateDecision(
                    image_id=c.image_id,
                    forecast_id=c.forecast_id,
                    predicted_count=float(c.predicted_count),
                    encrypted_size_bytes=c.encrypted_size_bytes,
                    score=c.score,
                    should_cache=True,
                    action="prefetch",
                    reason="selected_by_density_score",
                    already_cached=False,
                    has_full_history=c.has_full_history,
                    cid=c.cid,
                    cold_path=c.cold_path,
                    original_hash=c.original_hash,
                    dataset_image_id=c.dataset_image_id,
                    stratum=c.stratum,
                )
            )
        else:
            decisions.append(
                PlannedCandidateDecision(
                    image_id=c.image_id,
                    forecast_id=c.forecast_id,
                    predicted_count=float(c.predicted_count),
                    encrypted_size_bytes=c.encrypted_size_bytes,
                    score=c.score,
                    should_cache=False,
                    action="skip_not_selected",
                    reason="exceeds_prefetch_budget",
                    already_cached=False,
                    has_full_history=c.has_full_history,
                    cid=c.cid,
                    cold_path=c.cold_path,
                    original_hash=c.original_hash,
                    dataset_image_id=c.dataset_image_id,
                    stratum=c.stratum,
                )
            )

    ineligible_decisions.sort(key=lambda d: int(d.image_id))
    return decisions + ineligible_decisions


def _planner_budget_lock_key(
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    mode: str,
    forecast_date: date,
) -> int:
    raw = f"cache_plan_daily_budget:{chain_id}|{deployment_id}|{registry_address}|{mode}|{forecast_date.isoformat()}"
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return int(struct.unpack(">q", digest[:8])[0])


@contextmanager
def _daily_budget_advisory_lock(
    database_url: str,
    *,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    mode: str,
    forecast_date: date,
) -> Iterator[None]:
    """Serialize concurrent Cache Planner runs for the same (scope, mode, forecast_date) in PostgreSQL."""
    lock_id = _planner_budget_lock_key(chain_id, deployment_id, registry_address, mode, forecast_date)
    with get_connection(database_url) as lock_conn:
        with lock_conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (lock_id,))
        lock_conn.commit()
        try:
            yield
        finally:
            try:
                with lock_conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
                lock_conn.commit()
            except Exception:
                pass


def _load_cold_for_image(cold_dir: Path, cid: str, stored_cold_path: str | None) -> bytes:
    """Load encrypted blob strictly inside the deployment-scoped cold_dir (never sibling deployments)."""
    allowed_root = cold_dir.resolve()
    if stored_cold_path:
        raw = Path(stored_cold_path)
        candidate = (REPO_ROOT / raw if not raw.is_absolute() else raw).resolve()
        if not candidate.is_relative_to(allowed_root):
            raise CachePlannerError(
                f"Stored cold_path '{stored_cold_path}' escapes allowed deployment cold_dir '{allowed_root}'"
            )
        if candidate.is_file():
            return candidate.read_bytes()
    return load_cold_copy(allowed_root, cid)


def _build_default_ciphertext_verifier(
    keys_dir: Path,
    load_key_fn: Callable[[Path, int], bytes],
) -> Callable[[int, bytes, str], None]:
    """Mandatory AES-256-GCM decryption + original SHA-256 verification before RAM commit."""
    resolved_keys_dir = Path(keys_dir)

    def _verify(image_id: int, encrypted_bytes: bytes, expected_hash_hex: str) -> None:
        clean_hex = normalize_sha256_hex(expected_hash_hex, "original_hash")
        expected_hash = bytes.fromhex(clean_hex)
        aes_key = load_key_fn(resolved_keys_dir, image_id)
        try:
            plaintext = decrypt_image(encrypted_bytes, aes_key)
        except Exception as exc:
            raise IntegrityMismatchError(
                f"Prefetch AES-256-GCM verification failed for image #{image_id}: {exc}"
            ) from exc
        if not verify_sha256(plaintext, expected_hash):
            raise IntegrityMismatchError(
                f"Prefetch SHA-256 mismatch for image #{image_id}: decrypted bytes do not match on-chain original_hash"
            )

    return _verify


def _verify_forecaster_sha256(
    candidate: DemandForecaster,
    expected_model_sha256: str | None,
) -> DemandForecaster:
    if not isinstance(candidate, DemandForecaster):
        raise CachePlannerError(
            f"Forecaster must be a verified DemandForecaster instance, got {type(candidate).__name__}"
        )
    actual_sha = normalize_sha256_hex(candidate.model_sha256, "forecaster.model_sha256")
    if expected_model_sha256 is not None:
        expected_clean = normalize_sha256_hex(expected_model_sha256, "expected_model_sha256")
        if not hmac.compare_digest(actual_sha.lower(), expected_clean.lower()):
            raise CachePlannerError(
                f"Forecaster model SHA-256 ({actual_sha}) does not match expected production model ({expected_clean})"
            )
    return candidate


def _features_equal(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    try:
        return (
            int(a["lag1"]) == int(b["lag1"])
            and int(a["lag2"]) == int(b["lag2"])
            and int(a["lag7"]) == int(b["lag7"])
            and int(a["weekday"]) == int(b["weekday"])
            and abs(float(a["mean7"]) - float(b["mean7"])) <= 1e-12
        )
    except (KeyError, TypeError, ValueError):
        return False


def run_cache_plan_and_prefetch(
    *,
    database_url: str,
    cache: RAMCache,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    forecast_date: date,
    mode: str = "live_runtime",
    ipfs_cat_fn: Callable[[str], bytes],
    cold_dir: Path,
    keys_dir: Path | None = None,
    load_key_fn: Callable[[Path, int], bytes] = load_key,
    forecaster: DemandForecaster | None = None,
    forecaster_loader: Callable[[], DemandForecaster] | None = None,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    trusted_manifest_path: Path = DEFAULT_TRUSTED_MANIFEST_PATH,
    expected_model_sha256: str = EXPECTED_PRODUCTION_MODEL_SHA256,
    explicit_prefetch_budget_bytes: int | None = None,
    max_prefetch_ratio: float = DEFAULT_NFR03_MAX_PREFETCH_RATIO,
    traffic_lookback_days: int = DEFAULT_TRAFFIC_LOOKBACK_DAYS,
    require_full_history: bool = True,
    features_csv_path: Path = DEFAULT_DATASET_FEATURES_CSV,
    require_val_select_for_demo: bool = True,
    verify_ciphertext_fn: Callable[[int, bytes, str], None] | None = None,
    now: datetime | None = None,
) -> CachePlanExecutionResult:
    """Plan and execute sequential predictive prefetching with LRU fallback and PostgreSQL persistence.

    Hardened guarantees (LAB3-08R):
    - Mandatory cryptographic verification (AES-256-GCM + original SHA-256 via ``keys_dir`` or
      explicit ``verify_ciphertext_fn``) BEFORE ``commit_reservation``; corrupted blobs never enter RAM.
    - Strict ``cold_path`` containment inside the deployment-scoped ``cold_dir`` (no sibling reads).
    - Single shared daily prefetch budget across ``(scope, mode, forecast_date)`` enforced via
      PostgreSQL advisory lock + ``cache_plans`` history, including repeat runs after eviction and
      conservative accounting for failed / size-mismatched transfers.
    - Selected resident objects are protected during plan execution so prefetching C never evicts
      selected resident A when an unselected candidate B can be evicted (reactive user LRU unchanged).
    - Re-planning the same date reuses exact matching ``ml_forecasts`` rows rather than mutating
      published decisions or creating duplicate forecasts solely to republish.
    """
    cid_num = normalize_uint256(chain_id, "chain_id")
    dep = normalize_deployment_id(deployment_id)
    reg = normalize_eth_address(registry_address, "registry_address")
    if mode not in {"live_runtime", "synthetic_demo"}:
        raise CachePlannerError(f"Unsupported mode '{mode}'; expected 'live_runtime' or 'synthetic_demo'")

    if verify_ciphertext_fn is not None:
        effective_verifier = verify_ciphertext_fn
    elif keys_dir is not None:
        effective_verifier = _build_default_ciphertext_verifier(keys_dir, load_key_fn)
    else:
        raise CachePlannerError(
            "Mandatory cryptographic prefetch verification requires either keys_dir or verify_ciphertext_fn"
        )

    ts = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    capacity_bytes = cache.capacity_bytes

    with _daily_budget_advisory_lock(
        database_url,
        chain_id=cid_num,
        deployment_id=dep,
        registry_address=reg,
        mode=mode,
        forecast_date=forecast_date,
    ):
        # 1. Compute leakage-free daily budget cap & remaining budget across prior runs of this date.
        with get_connection(database_url) as conn:
            traffic = get_completed_user_served_bytes(
                conn,
                chain_id=cid_num,
                deployment_id=dep,
                registry_address=reg,
                before_date=forecast_date,
                lookback_days=traffic_lookback_days,
            )
            prior_usage = get_daily_prefetch_budget_usage(
                conn,
                chain_id=cid_num,
                deployment_id=dep,
                registry_address=reg,
                mode=mode,
                forecast_date=forecast_date,
            )
            catalog = list_images(
                conn,
                chain_id=cid_num,
                deployment_id=dep,
                registry_address=reg,
                limit=10_000,
            )

        daily_budget_cap, budget_source = compute_planned_prefetch_budget_bytes(
            capacity_bytes=capacity_bytes,
            trailing_avg_daily_user_bytes=float(traffic["avg_daily_user_bytes"]),
            max_prefetch_ratio=max_prefetch_ratio,
            explicit_budget_bytes=explicit_prefetch_budget_bytes,
        )
        previously_consumed_bytes = int(prior_usage["consumed_bytes"])
        remaining_daily_budget = max(0, daily_budget_cap - previously_consumed_bytes)

        def _record_fallback(reason: str) -> CachePlanExecutionResult:
            LOGGER.warning("Cache Planner falling back to reactive LRU: %s", reason)
            with get_connection(database_url) as conn:
                plan_row = save_cache_plan(
                    conn,
                    chain_id=cid_num,
                    deployment_id=dep,
                    registry_address=reg,
                    mode=mode,
                    model_sha256=None,
                    forecast_date=forecast_date,
                    capacity_bytes=capacity_bytes,
                    prefetch_budget_bytes=remaining_daily_budget,
                    status="fallback_lru",
                    fallback_mode=True,
                    fallback_reason=reason[:1000],
                    items=[],
                )
            return CachePlanExecutionResult(
                plan_row=plan_row,
                mode=mode,
                forecast_date=forecast_date,
                model_sha256=None,
                fallback_mode=True,
                fallback_reason=reason,
                capacity_bytes=capacity_bytes,
                planned_prefetch_budget_bytes=remaining_daily_budget,
                budget_source=budget_source,
                trailing_avg_daily_user_bytes=float(traffic["avg_daily_user_bytes"]),
                actual_prefetch_bytes_transferred=0,
                actual_prefetch_bytes_cached=0,
                decisions=(),
                items=(),
                daily_budget_cap_bytes=daily_budget_cap,
                daily_budget_previously_consumed_bytes=previously_consumed_bytes,
                actual_prefetch_bytes_charged=0,
            )

        # 2. Load & SHA-256 verify frozen production LightGBM model on ALL loading paths.
        try:
            if forecaster is not None:
                active_forecaster = _verify_forecaster_sha256(forecaster, expected_model_sha256)
            elif forecaster_loader is not None:
                active_forecaster = _verify_forecaster_sha256(forecaster_loader(), expected_model_sha256)
            else:
                active_forecaster = load_verified_oracle_forecaster(
                    artifacts_dir=artifacts_dir,
                    trusted_manifest_path=trusted_manifest_path,
                    expected_model_sha256=expected_model_sha256,
                )
        except Exception as exc:
            return _record_fallback(f"ML model unavailable or SHA-256 verification failed: {exc}")

        # 3. Extract features, run inference (keeping candidate metadata; persist/reuse after selection).
        period_start_dt, period_end_dt, _, _ = date_to_utc_period_bounds(forecast_date)
        scored_candidates: list[CandidateScore] = []
        prepared_by_image: dict[int, dict[str, Any]] = {}

        try:
            with get_connection(database_url) as conn:
                for img in catalog:
                    img_id = int(img["image_id"])
                    history_metadata: dict[str, Any] | None = None
                    if mode == "synthetic_demo":
                        ds_id = img["dataset_image_id"]
                        if ds_id is None:
                            continue
                        demo_info = extract_synthetic_demo_features(
                            dataset_image_id=int(ds_id),
                            forecast_date=forecast_date,
                            features_csv_path=features_csv_path,
                            require_val_select=require_val_select_for_demo,
                        )
                        features = demo_info["features"]
                        feature_source = demo_info["feature_source"]
                        has_full_history = True
                        resolved_ds_id: int | None = int(ds_id)
                    else:
                        live_info = build_live_ml_features(
                            conn,
                            chain_id=cid_num,
                            deployment_id=dep,
                            registry_address=reg,
                            image_id=img_id,
                            forecast_date=forecast_date,
                            now=ts,
                        )
                        features = live_info["features"]
                        feature_source = live_info["feature_source"]
                        has_full_history = bool(live_info["has_full_7d_history"])
                        resolved_ds_id = None
                        history_metadata = {
                            "availableHistoryDays": live_info["available_history_days"],
                            "hasFull7dHistory": live_info["has_full_7d_history"],
                            "isColdStart": live_info["is_cold_start"],
                            "missingHistoryDates": live_info["missing_history_dates"],
                            "firstFullObservedDate": live_info["first_full_observed_date"].isoformat(),
                        }

                    pred = active_forecaster.predict_one(features, include_interval=True, include_shap=True)
                    key = CacheKey(
                        chain_id=cid_num,
                        deployment_id=dep,
                        registry_address=reg,
                        image_id=img_id,
                    )
                    prepared_by_image[img_id] = {
                        "features": features,
                        "feature_source": feature_source,
                        "resolved_ds_id": resolved_ds_id,
                        "history_metadata": history_metadata,
                        "pred": pred,
                    }
                    scored_candidates.append(
                        CandidateScore(
                            image_id=img_id,
                            predicted_count=float(pred["prediction"]),
                            encrypted_size_bytes=int(img["encrypted_size_bytes"]),
                            already_cached=cache.contains(key),
                            has_full_history=has_full_history,
                            forecast_id=None,
                            cid=str(img["cid"]),
                            cold_path=str(img["cold_path"]),
                            original_hash=str(img["original_hash"]),
                            dataset_image_id=resolved_ds_id,
                            stratum=str(pred["stratum"]),
                        )
                    )
        except Exception as exc:
            return _record_fallback(f"ML inference or feature preparation failed: {exc}")

        # 4. Run deterministic ranking & selection within remaining_daily_budget.
        raw_decisions = select_prefetch_candidates(
            scored_candidates,
            capacity_bytes=capacity_bytes,
            prefetch_budget_bytes=remaining_daily_budget,
            require_full_history=require_full_history if mode == "live_runtime" else False,
        )

        # Persist or cleanly reuse matching ml_forecasts rows without mutating published decisions.
        decisions: list[PlannedCandidateDecision] = []
        reused_forecast_ids: set[int] = set()
        with get_connection(database_url) as conn:
            for dec in raw_decisions:
                prep = prepared_by_image[dec.image_id]
                existing_rows = list_ml_forecasts(
                    conn,
                    chain_id=cid_num,
                    deployment_id=dep,
                    registry_address=reg,
                    mode=mode,
                    image_id=dec.image_id,
                    forecast_date=forecast_date,
                    limit=50,
                )
                matching_same_decision: dict[str, Any] | None = None
                matching_undecided: dict[str, Any] | None = None
                for row in existing_rows:
                    if (
                        str(row["model_sha256"]) == active_forecaster.model_sha256
                        and str(row["feature_source"]) == prep["feature_source"]
                        and row["dataset_image_id"] == prep["resolved_ds_id"]
                        and _features_equal(row["features_json"], prep["features"])
                    ):
                        if row["should_cache"] == dec.should_cache and matching_same_decision is None:
                            matching_same_decision = row
                        elif row["should_cache"] is None and matching_undecided is None:
                            matching_undecided = row

                if matching_same_decision is not None:
                    fc_id = int(matching_same_decision["forecast_id"])
                    reused_forecast_ids.add(fc_id)
                elif matching_undecided is not None:
                    fc_id = int(matching_undecided["forecast_id"])
                    update_ml_forecast_should_cache(
                        conn,
                        forecast_id=fc_id,
                        chain_id=cid_num,
                        deployment_id=dep,
                        registry_address=reg,
                        should_cache=dec.should_cache,
                    )
                    reused_forecast_ids.add(fc_id)
                else:
                    pred = prep["pred"]
                    fc_row = save_ml_forecast(
                        conn,
                        chain_id=cid_num,
                        deployment_id=dep,
                        registry_address=reg,
                        image_id=dec.image_id,
                        model_sha256=active_forecaster.model_sha256,
                        forecast_date=forecast_date,
                        period_start=period_start_dt,
                        period_end=period_end_dt,
                        mode=mode,
                        feature_source=prep["feature_source"],
                        dataset_image_id=prep["resolved_ds_id"],
                        features=prep["features"],
                        raw_prediction=float(pred["raw_prediction"]),
                        predicted_count=float(pred["prediction"]),
                        interval_low=float(pred["lower"]),
                        interval_high=float(pred["upper"]),
                        nominal_coverage=float(pred["nominal_coverage"]),
                        clipped_to_zero=bool(pred["clipped_to_zero"]),
                        shap_values=pred["shap_contributions"],
                        base_value=float(pred["shap_base_value"]),
                        should_cache=None,
                    )
                    fc_id = int(fc_row["forecast_id"])
                    update_ml_forecast_should_cache(
                        conn,
                        forecast_id=fc_id,
                        chain_id=cid_num,
                        deployment_id=dep,
                        registry_address=reg,
                        should_cache=dec.should_cache,
                    )

                decisions.append(
                    PlannedCandidateDecision(
                        image_id=dec.image_id,
                        forecast_id=fc_id,
                        predicted_count=dec.predicted_count,
                        encrypted_size_bytes=dec.encrypted_size_bytes,
                        score=dec.score,
                        should_cache=dec.should_cache,
                        action=dec.action,
                        reason=dec.reason,
                        already_cached=dec.already_cached,
                        has_full_history=dec.has_full_history,
                        cid=dec.cid,
                        cold_path=dec.cold_path,
                        original_hash=dec.original_hash,
                        dataset_image_id=dec.dataset_image_id,
                        stratum=dec.stratum,
                        history_metadata=prep["history_metadata"],
                    )
                )

        # 5. Protect selected resident objects during predictive plan execution (fixes A/B/C defect
        #    while keeping standard reactive LRU for normal user requests).
        selected_keys = frozenset(
            CacheKey(
                chain_id=cid_num,
                deployment_id=dep,
                registry_address=reg,
                image_id=d.image_id,
            )
            for d in decisions
            if d.should_cache
        )

        actual_transferred_bytes = 0
        actual_charged_bytes = 0
        actual_cached_bytes = 0
        plan_items: list[dict[str, Any]] = []

        for dec in decisions:
            key = CacheKey(
                chain_id=cid_num,
                deployment_id=dep,
                registry_address=reg,
                image_id=dec.image_id,
            )
            base_item: dict[str, Any] = {
                "image_id": dec.image_id,
                "forecast_id": dec.forecast_id,
                "reused_forecast": dec.forecast_id in reused_forecast_ids,
                "predicted_count": dec.predicted_count,
                "encrypted_size_bytes": dec.encrypted_size_bytes,
                "score": dec.score,
                "stratum": dec.stratum,
                "should_cache": dec.should_cache,
                "planned_action": dec.action,
                "reason": dec.reason,
                "transfer_status": "not_scheduled",
                "source": "none",
                "bytes_transferred": 0,
                "budget_charged_bytes": 0,
                "accounting_basis": "none",
                "duration_ms": 0,
                "in_ram_cache_after": False,
            }
            if dec.history_metadata is not None:
                base_item["history_metadata"] = dict(dec.history_metadata)

            if dec.action == "skip_already_cached":
                base_item["transfer_status"] = "skipped_already_cached"
                base_item["source"] = "ram_cache"
                plan_items.append(base_item)
                continue

            if dec.action != "prefetch":
                plan_items.append(base_item)
                continue

            if cache.contains(key):
                base_item["transfer_status"] = "skipped_already_cached"
                base_item["source"] = "ram_cache"
                plan_items.append(base_item)
                continue

            if actual_charged_bytes + dec.encrypted_size_bytes > remaining_daily_budget:
                base_item["transfer_status"] = "skipped_budget_exhausted"
                plan_items.append(base_item)
                continue

            t0 = time.perf_counter()
            source_used = "none"
            fetched_bytes = 0
            charged_bytes = 0
            accounting_basis = "none"
            status_str = "error"
            err_detail: str | None = None

            with cache.reservation_guard(
                key,
                dec.encrypted_size_bytes,
                protected_keys=selected_keys,
            ) as outcome:
                if outcome.status != "reserved" or outcome.reservation is None:
                    base_item["transfer_status"] = f"skipped_{outcome.status}"
                    plan_items.append(base_item)
                    continue

                reservation = outcome.reservation
                try:
                    if not dec.cid or not dec.original_hash:
                        raise CachePlannerError(
                            f"Candidate image #{dec.image_id} is missing cid or original_hash for verified prefetch"
                        )
                    try:
                        data = ipfs_cat_fn(dec.cid)
                        source_used = "ipfs"
                    except (IpfsError, Exception) as ipfs_exc:
                        LOGGER.debug(
                            "Prefetch IPFS miss/error for image %s (%s); trying cold storage",
                            dec.image_id,
                            ipfs_exc,
                        )
                        data = _load_cold_for_image(cold_dir, dec.cid, dec.cold_path)
                        source_used = "cold_storage"

                    fetched_bytes = len(data)
                    actual_transferred_bytes += fetched_bytes

                    if len(data) <= MIN_ENCRYPTED_SIZE or not data.startswith(HEADER_AAD):
                        charged_bytes = max(dec.encrypted_size_bytes, fetched_bytes)
                        accounting_basis = "conservative_rejected_payload_upper_bound"
                        raise IntegrityMismatchError(
                            f"Encrypted blob for image {dec.image_id} failed HIMG header check"
                        )
                    if len(data) != dec.encrypted_size_bytes:
                        charged_bytes = max(dec.encrypted_size_bytes, fetched_bytes)
                        accounting_basis = "conservative_size_mismatch_upper_bound"
                        raise SizeMismatchError(
                            f"Actual encrypted size ({len(data)} B) != catalog encrypted_size_bytes ({dec.encrypted_size_bytes} B)"
                        )

                    # Mandatory AES-256-GCM + original SHA-256 verification BEFORE commit_reservation!
                    effective_verifier(dec.image_id, data, dec.original_hash)

                    cache.commit_reservation(reservation, data)
                    charged_bytes = fetched_bytes
                    accounting_basis = "exact_verified_encrypted_bytes"
                    actual_cached_bytes += fetched_bytes
                    status_str = "success"
                except Exception as exc:
                    err_detail = str(exc)
                    status_str = "error"
                    if charged_bytes == 0:
                        # Conservative upper-bound accounting when exact partial network transfer is unknown.
                        charged_bytes = max(dec.encrypted_size_bytes, fetched_bytes)
                        accounting_basis = (
                            "conservative_rejected_payload_upper_bound"
                            if fetched_bytes > 0
                            else "conservative_expected_size_upper_bound"
                        )
                    # reservation_guard's finally guarantees release if commit_reservation did not consume it!

            actual_charged_bytes += charged_bytes
            elapsed_ms = max(0, int(round((time.perf_counter() - t0) * 1000.0)))
            log_source = source_used if status_str == "success" else "none"
            log_bytes = fetched_bytes if status_str == "success" else 0
            with get_connection(database_url) as conn:
                record_access_log(
                    conn,
                    chain_id=cid_num,
                    deployment_id=dep,
                    registry_address=reg,
                    image_id=dec.image_id,
                    requester_address=None,
                    request_type="prefetch",
                    status=status_str,
                    source=log_source,
                    duration_ms=elapsed_ms,
                    bytes_served=log_bytes,
                    timestamp=ts,
                )

            base_item["transfer_status"] = "prefetched" if status_str == "success" else "failed"
            base_item["source"] = source_used
            base_item["bytes_transferred"] = fetched_bytes
            base_item["budget_charged_bytes"] = charged_bytes
            base_item["accounting_basis"] = accounting_basis
            base_item["duration_ms"] = elapsed_ms
            if err_detail is not None:
                base_item["error"] = err_detail[:500]
            plan_items.append(base_item)

        # Record final actual RAM residency separately from planned should_cache / transfer_status.
        for item in plan_items:
            item_key = CacheKey(
                chain_id=cid_num,
                deployment_id=dep,
                registry_address=reg,
                image_id=int(item["image_id"]),
            )
            item["in_ram_cache_after"] = cache.contains(item_key)

        with get_connection(database_url) as conn:
            plan_row = save_cache_plan(
                conn,
                chain_id=cid_num,
                deployment_id=dep,
                registry_address=reg,
                mode=mode,
                model_sha256=active_forecaster.model_sha256,
                forecast_date=forecast_date,
                capacity_bytes=capacity_bytes,
                prefetch_budget_bytes=remaining_daily_budget,
                status="completed",
                fallback_mode=False,
                fallback_reason=None,
                items=plan_items,
            )

        return CachePlanExecutionResult(
            plan_row=plan_row,
            mode=mode,
            forecast_date=forecast_date,
            model_sha256=active_forecaster.model_sha256,
            fallback_mode=False,
            fallback_reason=None,
            capacity_bytes=capacity_bytes,
            planned_prefetch_budget_bytes=remaining_daily_budget,
            budget_source=budget_source,
            trailing_avg_daily_user_bytes=float(traffic["avg_daily_user_bytes"]),
            actual_prefetch_bytes_transferred=actual_transferred_bytes,
            actual_prefetch_bytes_cached=actual_cached_bytes,
            decisions=tuple(decisions),
            items=tuple(plan_items),
            daily_budget_cap_bytes=daily_budget_cap,
            daily_budget_previously_consumed_bytes=previously_consumed_bytes,
            actual_prefetch_bytes_charged=actual_charged_bytes,
        )


def publish_planner_decision_via_oracle(
    *,
    oracle_service: OracleService,
    plan_result: CachePlanExecutionResult,
    image_id: int,
    now: datetime | None = None,
    features_csv_path: Path = DEFAULT_DATASET_FEATURES_CSV,
    require_val_select_for_demo: bool = True,
) -> tuple[PreparedForecastJob, ProcessJobResult]:
    """Publish a Cache Planner decision via OracleService reusing the EXACT saved ml_forecasts row.

    Refuses to publish anything when plan_result is in fallback_mode=True (never publishes fake audits).
    Always sets decision_source='cache_planner' and links oracle_jobs.forecast_id directly to the
    planner's persisted ml_forecasts row.
    """
    if plan_result.fallback_mode:
        raise CachePlannerError(
            "Cannot publish ML audit to blockchain while Cache Planner is in fallback_lru mode"
        )
    decision = next((d for d in plan_result.decisions if d.image_id == int(image_id)), None)
    if decision is None or decision.forecast_id is None:
        raise CachePlannerError(
            f"Image #{image_id} has no recorded Cache Planner forecast decision in plan #{plan_result.plan_row['plan_id']}"
        )

    prepared = oracle_service.request_audit(
        onchain_image_id=decision.image_id,
        mode=plan_result.mode,
        forecast_date=plan_result.forecast_date,
        should_cache=decision.should_cache,
        decision_source="cache_planner",
        dataset_image_id=decision.dataset_image_id if plan_result.mode == "synthetic_demo" else None,
        now=now,
        features_csv_path=features_csv_path,
        require_val_select_for_demo=require_val_select_for_demo,
        existing_forecast_id=decision.forecast_id,
        existing_forecast_stratum=decision.stratum,
        existing_history_metadata=decision.history_metadata,
    )
    target_job_id = int(prepared.job["job_id"])
    if prepared.job["status"] == "confirmed":
        proc_res = ProcessJobResult(
            job_id=target_job_id,
            status="confirmed",
            audit_id=int(prepared.job["audit_id"]),
            tx_hash=str(prepared.job["tx_hash"]),
            tx_nonce=prepared.job["tx_nonce"],
            report_uri=str(prepared.job["report_uri"]),
            report_hash=str(prepared.job["report_hash"]),
            input_data_hash=str(prepared.job["input_data_hash"]),
            model_registered=True,
            reconciled_existing=True,
        )
        return prepared, proc_res

    proc_res = oracle_service.process_job(target_job_id, now=now)
    if proc_res is None or proc_res.job_id != target_job_id:
        raise CachePlannerError(f"OracleService failed to process planner job #{target_job_id}: {proc_res}")
    return prepared, proc_res
