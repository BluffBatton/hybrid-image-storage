"""Reproducible 5-strategy caching simulator on the frozen TEST split (LAB3-08).

Compares 5 strategies under identical conditions, request order, capacity (10% of catalog
encrypted bytes per NFR-03), LRU eviction rules, leakage-free daily prefetch budgets,
and modeled latencies:
1. LRU (reactive baseline, zero prefetch)
2. Persistence (lag1)
3. Poisson Regression
4. Random Forest
5. LightGBM

Scientific integrity guarantees:
- Uses ONLY frozen ml/artifacts/test_predictions.csv (2026-10-19..2026-11-01) and
  immutable data/raw/access_log.csv + data/raw/images.csv; performs ZERO retraining,
  ZERO calibration, and ZERO hyperparameter/algorithm tuning on TEST.
- Daily prefetch runs strictly BEFORE the first user request of UTC date d and uses
  ONLY completed prior days (< d) to compute the planned daily prefetch budget.
- Synthetic encrypted sizes and modeled latencies are explicitly documented as simulation
  assumptions and are NOT presented as live network load benchmarks (Lab 4 scope).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import json
import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from backend.cache.planner import (
    CandidateScore,
    DEFAULT_NFR03_MAX_PREFETCH_RATIO,
    DEFAULT_TRAFFIC_LOOKBACK_DAYS,
    compute_planned_prefetch_budget_bytes,
    select_prefetch_candidates,
)
from backend.cache.ram_cache import CacheKey, RAMCache
from backend.crypto_storage import MIN_ENCRYPTED_SIZE
from ml.config import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_DATA_DIR,
    REPO_ROOT,
    SEED,
    TEST_PREDICTIONS_FILENAME,
)

SIM_CHAIN_ID = 31337
SIM_DEPLOYMENT_ID = "offline-test-simulation"
SIM_REGISTRY_ADDRESS = "0x5fbdb2315678afecb367f032d93f642f64180aa3"

TEST_START_DATE = "2026-10-19"
TEST_END_DATE = "2026-11-01"
DEFAULT_CAPACITY_FRACTION = 0.10
DEFAULT_SYNTHETIC_MIN_PLAINTEXT_BYTES = 65_536    # 64 KiB
DEFAULT_SYNTHETIC_MAX_PLAINTEXT_BYTES = 524_288   # 512 KiB (within Lab 1 <= 1 MiB NFR-01/03 spec)

# Modeled latency assumptions (deterministic, fixed before TEST evaluation; NOT a live benchmark).
DEFAULT_RAM_BASE_LATENCY_MS = 8.0
DEFAULT_RAM_MS_PER_BYTE = 0.00001
DEFAULT_IPFS_BASE_LATENCY_MS = 85.0
DEFAULT_IPFS_MS_PER_BYTE = 0.00005

NFR03_MIN_LATENCY_REDUCTION_PCT = 15.0
NFR03_MAX_PREFETCH_OVERHEAD_RATIO = 0.20

# Trusted SHA-256 digests pinned from immutable Lab 1 data/metadata.json and
# the frozen LAB3-ML-CHECKPOINT scientific archive (lab3_ml_scientific_archive.zip).
EXPECTED_IMAGES_CSV_SHA256 = (
    "ce2f10b35c02d077044299d663de76f689d95dbb859f440a76cf075f7668d47f"
)
EXPECTED_ACCESS_LOG_CSV_SHA256 = (
    "3d047d9d791de61c8d2303287dba771c309e6b218d86b029aff39fa14d6c3f22"
)
EXPECTED_TEST_PREDICTIONS_CSV_SHA256 = (
    "6264d04e1074d80228919cec1440f9127603b3733d631a4f5ef67603c644a9bd"
)

STRATEGY_SPECS: tuple[tuple[str, str | None, str], ...] = (
    ("lru", None, "LRU (Reactive Baseline)"),
    ("persistence_lag1", "baseline_persistence", "Persistence (lag1)"),
    ("poisson", "poisson", "Poisson Regression"),
    ("random_forest", "random_forest", "Random Forest"),
    ("lightgbm", "lightgbm", "LightGBM"),
)


class SimulatorProvenanceError(RuntimeError):
    """Raised when frozen test_predictions.csv or Lab 1 access_log.csv fails alignment checks."""


@dataclass(frozen=True)
class StrategySimulationMetrics:
    strategy_id: str
    display_name: str
    model_id: str | None
    user_requests: int
    cache_hits: int
    cache_misses: int
    hit_rate: float
    avg_latency_ms: float
    p95_latency_ms: float
    user_served_bytes: int
    planned_prefetch_budget_total_bytes: int
    prefetch_bytes: int
    prefetch_bytes_ratio: float
    evictions: int
    max_used_bytes: int
    max_total_bytes: int
    capacity_violations: int
    latency_improvement_vs_lru_pct: float = 0.0
    nfr03_latency_pass: bool = False
    nfr03_overhead_pass: bool = False
    nfr03_pass: bool = False
    nfr04_pass: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "display_name": self.display_name,
            "model_id": self.model_id,
            "user_requests": self.user_requests,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "hit_rate": round(self.hit_rate, 6),
            "avg_latency_ms": round(self.avg_latency_ms, 4),
            "p95_latency_ms": round(self.p95_latency_ms, 4),
            "user_served_bytes": self.user_served_bytes,
            "planned_prefetch_budget_total_bytes": self.planned_prefetch_budget_total_bytes,
            "prefetch_bytes": self.prefetch_bytes,
            "prefetch_bytes_ratio": round(self.prefetch_bytes_ratio, 6),
            "evictions": self.evictions,
            "max_used_bytes": self.max_used_bytes,
            "max_total_bytes": self.max_total_bytes,
            "capacity_violations": self.capacity_violations,
            "latency_improvement_vs_lru_pct": round(self.latency_improvement_vs_lru_pct, 4),
            "nfr03_latency_pass": self.nfr03_latency_pass,
            "nfr03_overhead_pass": self.nfr03_overhead_pass,
            "nfr03_pass": self.nfr03_pass,
            "nfr04_pass": self.nfr04_pass,
        }


def generate_synthetic_encrypted_sizes(
    image_ids: list[int],
    *,
    seed: int = SEED,
    min_plaintext_bytes: int = DEFAULT_SYNTHETIC_MIN_PLAINTEXT_BYTES,
    max_plaintext_bytes: int = DEFAULT_SYNTHETIC_MAX_PLAINTEXT_BYTES,
) -> dict[int, int]:
    """Deterministically assign synthetic encrypted file sizes (plaintext + 33B HIMG AES-GCM overhead)."""
    rng = np.random.default_rng(seed)
    sizes: dict[int, int] = {}
    for img_id in sorted(image_ids):
        plaintext_sz = int(rng.integers(min_plaintext_bytes, max_plaintext_bytes + 1))
        sizes[int(img_id)] = plaintext_sz + MIN_ENCRYPTED_SIZE
    return sizes


def _verify_file_sha256(path: Path, expected_sha256: str, *, label: str) -> str:
    """Read file bytes once and verify exact SHA-256 against the trusted digest."""
    if not path.is_file():
        raise SimulatorProvenanceError(f"Required {label} not found: {path}")
    actual = hashlib.sha256(path.read_bytes()).hexdigest().lower()
    expected = expected_sha256.strip().lower()
    if not hmac.compare_digest(actual, expected):
        raise SimulatorProvenanceError(
            f"SHA-256 provenance mismatch for {label} ({path.name}): "
            f"expected {expected}, got {actual}"
        )
    return actual


def _verify_lab1_metadata_digests(data_dir: Path) -> tuple[str, str]:
    """Cross-check data/metadata.json against pinned immutable Lab 1 CSV digests."""
    metadata_path = data_dir / "metadata.json"
    if not metadata_path.is_file():
        raise SimulatorProvenanceError(f"Lab 1 metadata.json not found: {metadata_path}")
    meta = json.loads(metadata_path.read_text(encoding="utf-8"))
    files_meta = meta.get("files") or {}
    meta_img_sha = str((files_meta.get("raw/images.csv") or {}).get("sha256", "")).lower()
    meta_log_sha = str((files_meta.get("raw/access_log.csv") or {}).get("sha256", "")).lower()
    if not hmac.compare_digest(meta_img_sha, EXPECTED_IMAGES_CSV_SHA256):
        raise SimulatorProvenanceError(
            f"data/metadata.json raw/images.csv sha256 ({meta_img_sha}) != trusted ({EXPECTED_IMAGES_CSV_SHA256})"
        )
    if not hmac.compare_digest(meta_log_sha, EXPECTED_ACCESS_LOG_CSV_SHA256):
        raise SimulatorProvenanceError(
            f"data/metadata.json raw/access_log.csv sha256 ({meta_log_sha}) != trusted ({EXPECTED_ACCESS_LOG_CSV_SHA256})"
        )
    return meta_img_sha, meta_log_sha


def _load_catalog_image_ids(images_csv: Path) -> list[int]:
    if not images_csv.is_file():
        raise SimulatorProvenanceError(f"Lab 1 images.csv not found: {images_csv}")
    ids: list[int] = []
    seen: set[int] = set()
    with images_csv.open("r", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            img_id = int(row["image_id"])
            if img_id in seen:
                raise SimulatorProvenanceError(f"Duplicate image_id={img_id} in {images_csv}")
            seen.add(img_id)
            ids.append(img_id)
    ids.sort()
    if len(ids) != 1000:
        raise SimulatorProvenanceError(f"Expected 1000 catalog images, got {len(ids)}")
    return ids


def _load_and_verify_test_predictions(
    test_predictions_csv: Path,
    *,
    expected_image_ids: set[int],
) -> tuple[dict[str, dict[str, dict[int, float]]], dict[str, dict[int, int]], list[str]]:
    """Load frozen test_predictions.csv and reject duplicates, invalid values, or target inconsistencies."""
    if not test_predictions_csv.is_file():
        raise SimulatorProvenanceError(
            f"Frozen {TEST_PREDICTIONS_FILENAME} not found at {test_predictions_csv}. "
            "Restore it from lab3_ml_scientific_archive.zip rather than fabricating predictions."
        )
    preds_by_model: dict[str, dict[str, dict[int, float]]] = {}
    targets_by_date: dict[str, dict[int, int]] = {}
    seen_rows: set[tuple[str, str, int]] = set()

    with test_predictions_csv.open("r", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            model_id = row["model_id"].strip()
            d_str = row["date"].strip()
            img_id = int(row["image_id"])
            if img_id not in expected_image_ids:
                raise SimulatorProvenanceError(
                    f"Unexpected image_id={img_id} not present in Lab 1 catalog"
                )
            row_key = (model_id, d_str, img_id)
            if row_key in seen_rows:
                raise SimulatorProvenanceError(
                    f"Duplicate (model_id, date, image_id) row in {test_predictions_csv.name}: {row_key}"
                )
            seen_rows.add(row_key)

            pred_val = float(row["prediction"])
            raw_target = float(row["target_count"])
            if not math.isfinite(pred_val) or pred_val < 0.0:
                raise SimulatorProvenanceError(
                    f"Invalid non-finite or negative prediction in {test_predictions_csv}: {row}"
                )
            if not math.isfinite(raw_target) or raw_target < 0.0 or not raw_target.is_integer():
                raise SimulatorProvenanceError(
                    f"Invalid non-integer or negative target_count in {test_predictions_csv}: {row}"
                )
            target_val = int(raw_target)

            preds_by_model.setdefault(model_id, {}).setdefault(d_str, {})[img_id] = pred_val
            date_targets = targets_by_date.setdefault(d_str, {})
            if img_id in date_targets and date_targets[img_id] != target_val:
                raise SimulatorProvenanceError(
                    f"Inconsistent target_count across models for ({d_str}, image #{img_id}): "
                    f"previously {date_targets[img_id]}, model '{model_id}' has {target_val}"
                )
            date_targets[img_id] = target_val

    required_models = {"baseline_persistence", "poisson", "random_forest", "lightgbm"}
    if not required_models.issubset(preds_by_model.keys()):
        raise SimulatorProvenanceError(
            f"Missing required models in test_predictions.csv: expected {sorted(required_models)}, "
            f"got {sorted(preds_by_model.keys())}"
        )

    all_dates = sorted(targets_by_date.keys())
    if not all_dates or all_dates[0] != TEST_START_DATE or all_dates[-1] != TEST_END_DATE or len(all_dates) != 14:
        raise SimulatorProvenanceError(
            f"Expected 14 TEST dates [{TEST_START_DATE}..{TEST_END_DATE}], got {all_dates[:2]}..{all_dates[-2:]} (n={len(all_dates)})"
        )

    for model_id in required_models:
        if sorted(preds_by_model[model_id].keys()) != all_dates:
            raise SimulatorProvenanceError(f"Date mismatch for model '{model_id}' in test_predictions.csv")
        for d_str in all_dates:
            if set(preds_by_model[model_id][d_str].keys()) != expected_image_ids:
                raise SimulatorProvenanceError(
                    f"Image coverage mismatch for model '{model_id}' on {d_str}"
                )

    return preds_by_model, targets_by_date, all_dates


def _load_and_verify_access_log(
    access_log_csv: Path,
    *,
    test_dates: list[str],
    targets_by_date: Mapping[str, Mapping[int, int]],
    lookback_days: int,
) -> tuple[dict[str, list[tuple[int, str, int]]], dict[str, list[int]]]:
    """Load chronological user requests for TEST dates and completed prior-day lookback history."""
    if not access_log_csv.is_file():
        raise SimulatorProvenanceError(f"Lab 1 access_log.csv not found: {access_log_csv}")

    test_date_set = set(test_dates)
    first_test_d = date.fromisoformat(test_dates[0])
    prior_dates = {
        (first_test_d - timedelta(days=offset)).isoformat()
        for offset in range(1, lookback_days + 1)
    }

    requests_by_test_date: dict[str, list[tuple[int, str, int]]] = {d: [] for d in test_dates}
    prior_image_ids_by_date: dict[str, list[int]] = {d: [] for d in sorted(prior_dates)}

    with access_log_csv.open("r", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            if row["request_type"] != "user" or row["status"] != "success":
                continue
            ts_str = row["timestamp"].strip()
            d_str = ts_str[:10]
            req_id = int(row["request_id"])
            img_id = int(row["image_id"])
            if d_str in test_date_set:
                requests_by_test_date[d_str].append((req_id, ts_str, img_id))
            elif d_str in prior_image_ids_by_date:
                prior_image_ids_by_date[d_str].append(img_id)

    # Sort each TEST day strictly chronologically by (timestamp, request_id) and verify alignment with test_predictions.csv!
    for d_str in test_dates:
        requests_by_test_date[d_str].sort(key=lambda item: (item[1], item[0]))
        actual_counts: dict[int, int] = {}
        for _, _, img_id in requests_by_test_date[d_str]:
            actual_counts[img_id] = actual_counts.get(img_id, 0) + 1
        expected_map = targets_by_date[d_str]
        for img_id, expected_cnt in expected_map.items():
            if actual_counts.get(img_id, 0) != expected_cnt:
                raise SimulatorProvenanceError(
                    f"Provenance mismatch on {d_str} for image #{img_id}: "
                    f"access_log count={actual_counts.get(img_id, 0)} != test_predictions target_count={expected_cnt}"
                )

    return requests_by_test_date, prior_image_ids_by_date


def _modeled_latency_ms(source: str, encrypted_size_bytes: int) -> float:
    if source == "ram_cache":
        return DEFAULT_RAM_BASE_LATENCY_MS + DEFAULT_RAM_MS_PER_BYTE * encrypted_size_bytes
    return DEFAULT_IPFS_BASE_LATENCY_MS + DEFAULT_IPFS_MS_PER_BYTE * encrypted_size_bytes


def simulate_single_strategy(
    *,
    strategy_id: str,
    display_name: str,
    model_id: str | None,
    test_dates: list[str],
    requests_by_test_date: Mapping[str, list[tuple[int, str, int]]],
    prior_daily_user_bytes: list[int],
    predictions_by_date: Mapping[str, Mapping[int, float]] | None,
    encrypted_sizes: Mapping[int, int],
    capacity_bytes: int,
    max_prefetch_ratio: float = DEFAULT_NFR03_MAX_PREFETCH_RATIO,
    lookback_days: int = DEFAULT_TRAFFIC_LOOKBACK_DAYS,
) -> StrategySimulationMetrics:
    """Replay one strategy on the real RAMCache over TEST days without any future-day leakage."""
    cache = RAMCache(capacity_bytes=capacity_bytes)
    payload_pool: dict[int, bytes] = {}
    key_pool: dict[int, CacheKey] = {
        img_id: CacheKey(
            chain_id=SIM_CHAIN_ID,
            deployment_id=SIM_DEPLOYMENT_ID,
            registry_address=SIM_REGISTRY_ADDRESS,
            image_id=img_id,
        )
        for img_id in encrypted_sizes
    }

    def _blob(img_id: int) -> bytes:
        b = payload_pool.get(img_id)
        if b is None:
            b = b"\x5a" * encrypted_sizes[img_id]
            payload_pool[img_id] = b
        return b

    rolling_completed_user_bytes: deque[int] = deque(prior_daily_user_bytes[-lookback_days:], maxlen=lookback_days)
    latencies_ms: list[float] = []
    user_requests = 0
    user_served_bytes = 0
    planned_budget_total = 0
    prefetch_bytes_total = 0

    for d_str in test_dates:
        # Step A: Daily predictive prefetch strictly BEFORE the first user request of UTC date d_str!
        if predictions_by_date is not None:
            avg_prior_daily_bytes = (
                sum(rolling_completed_user_bytes) / len(rolling_completed_user_bytes)
                if rolling_completed_user_bytes
                else 0.0
            )
            daily_budget, _ = compute_planned_prefetch_budget_bytes(
                capacity_bytes=capacity_bytes,
                trailing_avg_daily_user_bytes=avg_prior_daily_bytes,
                max_prefetch_ratio=max_prefetch_ratio,
            )
            planned_budget_total += daily_budget

            day_preds = predictions_by_date[d_str]
            candidates = [
                CandidateScore(
                    image_id=img_id,
                    predicted_count=float(day_preds[img_id]),
                    encrypted_size_bytes=encrypted_sizes[img_id],
                    already_cached=cache.contains(key_pool[img_id]),
                    has_full_history=True,
                )
                for img_id in sorted(encrypted_sizes.keys())
            ]
            decisions = select_prefetch_candidates(
                candidates,
                capacity_bytes=capacity_bytes,
                prefetch_budget_bytes=daily_budget,
                require_full_history=False,
            )

            selected_keys = frozenset(key_pool[d.image_id] for d in decisions if d.should_cache)
            day_prefetched = 0
            for dec in decisions:
                if dec.action != "prefetch":
                    continue
                if day_prefetched + dec.encrypted_size_bytes > daily_budget:
                    continue
                key = key_pool[dec.image_id]
                if cache.contains(key):
                    continue
                with cache.reservation_guard(
                    key,
                    dec.encrypted_size_bytes,
                    protected_keys=selected_keys,
                ) as outcome:
                    if outcome.status == "reserved" and outcome.reservation is not None:
                        cache.commit_reservation(outcome.reservation, _blob(dec.image_id))
                        day_prefetched += dec.encrypted_size_bytes
                        prefetch_bytes_total += dec.encrypted_size_bytes

        # Step B: Replay every user request of UTC date d_str in exact chronological order.
        day_user_bytes = 0
        for _req_id, _ts_str, img_id in requests_by_test_date[d_str]:
            user_requests += 1
            sz = encrypted_sizes[img_id]
            day_user_bytes += sz
            user_served_bytes += sz
            key = key_pool[img_id]

            cached = cache.get(key)
            if cached is not None:
                latencies_ms.append(_modeled_latency_ms("ram_cache", sz))
            else:
                latencies_ms.append(_modeled_latency_ms("ipfs", sz))
                # Reactive LRU admission on miss via exact byte reservation.
                with cache.reservation_guard(key, sz) as outcome:
                    if outcome.status == "reserved" and outcome.reservation is not None:
                        cache.commit_reservation(outcome.reservation, _blob(img_id))

        # Only AFTER UTC date d_str completes, append its user-served bytes to rolling history for d+1!
        rolling_completed_user_bytes.append(day_user_bytes)

    stats = cache.stats()
    avg_lat = float(np.mean(latencies_ms)) if latencies_ms else 0.0
    p95_lat = float(np.percentile(latencies_ms, 95)) if latencies_ms else 0.0
    overhead_ratio = (prefetch_bytes_total / user_served_bytes) if user_served_bytes > 0 else 0.0

    return StrategySimulationMetrics(
        strategy_id=strategy_id,
        display_name=display_name,
        model_id=model_id,
        user_requests=user_requests,
        cache_hits=stats.hits,
        cache_misses=stats.misses,
        hit_rate=stats.hit_rate,
        avg_latency_ms=avg_lat,
        p95_latency_ms=p95_lat,
        user_served_bytes=user_served_bytes,
        planned_prefetch_budget_total_bytes=planned_budget_total,
        prefetch_bytes=prefetch_bytes_total,
        prefetch_bytes_ratio=overhead_ratio,
        evictions=stats.evictions,
        max_used_bytes=stats.max_used_bytes,
        max_total_bytes=stats.max_total_bytes,
        capacity_violations=stats.capacity_violations,
        nfr04_pass=(stats.capacity_violations == 0 and stats.max_total_bytes <= capacity_bytes),
    )


def run_strategy_simulation(
    *,
    data_dir: Path = DEFAULT_DATA_DIR,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    output_dir: Path | None = None,
    capacity_fraction: float = DEFAULT_CAPACITY_FRACTION,
    max_prefetch_ratio: float = DEFAULT_NFR03_MAX_PREFETCH_RATIO,
    lookback_days: int = DEFAULT_TRAFFIC_LOOKBACK_DAYS,
    seed: int = SEED,
    expected_test_predictions_sha256: str = EXPECTED_TEST_PREDICTIONS_CSV_SHA256,
) -> dict[str, Any]:
    """Run all 5 caching strategies on the frozen TEST split with full SHA-256 provenance verification."""
    images_csv = data_dir / "raw" / "images.csv"
    access_log_csv = data_dir / "raw" / "access_log.csv"
    test_preds_csv = artifacts_dir / TEST_PREDICTIONS_FILENAME

    # Verify SHA-256 of ALL 3 inputs against pinned immutable Lab 1 metadata & scientific archive digests!
    expected_img_sha, expected_log_sha = _verify_lab1_metadata_digests(data_dir)
    verified_images_sha = _verify_file_sha256(images_csv, expected_img_sha, label="raw/images.csv")
    verified_access_log_sha = _verify_file_sha256(access_log_csv, expected_log_sha, label="raw/access_log.csv")
    verified_test_preds_sha = _verify_file_sha256(
        test_preds_csv,
        expected_test_predictions_sha256,
        label=TEST_PREDICTIONS_FILENAME,
    )

    image_ids = _load_catalog_image_ids(images_csv)
    preds_by_model, targets_by_date, test_dates = _load_and_verify_test_predictions(
        test_preds_csv, expected_image_ids=set(image_ids)
    )
    requests_by_test_date, prior_img_ids_by_date = _load_and_verify_access_log(
        access_log_csv,
        test_dates=test_dates,
        targets_by_date=targets_by_date,
        lookback_days=lookback_days,
    )

    encrypted_sizes = generate_synthetic_encrypted_sizes(image_ids, seed=seed)
    total_catalog_encrypted_bytes = sum(encrypted_sizes.values())
    capacity_bytes = int(math.floor(capacity_fraction * total_catalog_encrypted_bytes))

    prior_daily_user_bytes = [
        sum(encrypted_sizes[img_id] for img_id in prior_img_ids_by_date[d])
        for d in sorted(prior_img_ids_by_date.keys())
    ]

    raw_results: list[StrategySimulationMetrics] = []
    for strategy_id, model_id, display_name in STRATEGY_SPECS:
        metrics = simulate_single_strategy(
            strategy_id=strategy_id,
            display_name=display_name,
            model_id=model_id,
            test_dates=test_dates,
            requests_by_test_date=requests_by_test_date,
            prior_daily_user_bytes=prior_daily_user_bytes,
            predictions_by_date=preds_by_model[model_id] if model_id is not None else None,
            encrypted_sizes=encrypted_sizes,
            capacity_bytes=capacity_bytes,
            max_prefetch_ratio=max_prefetch_ratio,
            lookback_days=lookback_days,
        )
        raw_results.append(metrics)

    lru_avg_latency = next(r.avg_latency_ms for r in raw_results if r.strategy_id == "lru")
    final_results: list[StrategySimulationMetrics] = []
    for r in raw_results:
        improv_pct = (
            ((lru_avg_latency - r.avg_latency_ms) / lru_avg_latency) * 100.0
            if lru_avg_latency > 0.0
            else 0.0
        )
        lat_pass = improv_pct >= NFR03_MIN_LATENCY_REDUCTION_PCT
        ovh_pass = r.prefetch_bytes_ratio <= NFR03_MAX_PREFETCH_OVERHEAD_RATIO
        final_results.append(
            StrategySimulationMetrics(
                strategy_id=r.strategy_id,
                display_name=r.display_name,
                model_id=r.model_id,
                user_requests=r.user_requests,
                cache_hits=r.cache_hits,
                cache_misses=r.cache_misses,
                hit_rate=r.hit_rate,
                avg_latency_ms=r.avg_latency_ms,
                p95_latency_ms=r.p95_latency_ms,
                user_served_bytes=r.user_served_bytes,
                planned_prefetch_budget_total_bytes=r.planned_prefetch_budget_total_bytes,
                prefetch_bytes=r.prefetch_bytes,
                prefetch_bytes_ratio=r.prefetch_bytes_ratio,
                evictions=r.evictions,
                max_used_bytes=r.max_used_bytes,
                max_total_bytes=r.max_total_bytes,
                capacity_violations=r.capacity_violations,
                latency_improvement_vs_lru_pct=improv_pct,
                nfr03_latency_pass=lat_pass,
                nfr03_overhead_pass=ovh_pass,
                nfr03_pass=(lat_pass and ovh_pass),
                nfr04_pass=r.nfr04_pass,
            )
        )

    user_served_plaintext_bytes = final_results[0].user_served_bytes - (
        final_results[0].user_requests * MIN_ENCRYPTED_SIZE
    )

    payload: dict[str, Any] = {
        "schema_version": "1.1",
        "disclaimer": (
            "Offline deterministic cache simulation using synthetic encrypted file sizes and "
            "modeled RAM/IPFS latencies over the frozen Lab 1 TEST access log. "
            "Not a live network load benchmark (deferred to Lab 4)."
        ),
        "provenance": {
            "test_dates": {"start": test_dates[0], "end": test_dates[-1], "n_days": len(test_dates)},
            "prior_budget_window_dates": sorted(prior_img_ids_by_date.keys()),
            "test_predictions_csv_sha256": verified_test_preds_sha,
            "access_log_csv_sha256": verified_access_log_sha,
            "images_csv_sha256": verified_images_sha,
            "trusted_sha256_verified": True,
        },
        "simulation_assumptions": {
            "seed": seed,
            "catalog_images": len(image_ids),
            "synthetic_plaintext_bytes_range": [
                DEFAULT_SYNTHETIC_MIN_PLAINTEXT_BYTES,
                DEFAULT_SYNTHETIC_MAX_PLAINTEXT_BYTES,
            ],
            "encrypted_overhead_bytes": MIN_ENCRYPTED_SIZE,
            "total_catalog_encrypted_bytes": total_catalog_encrypted_bytes,
            "capacity_fraction": capacity_fraction,
            "capacity_bytes": capacity_bytes,
            "user_served_encrypted_bytes": final_results[0].user_served_bytes,
            "user_served_plaintext_bytes": user_served_plaintext_bytes,
            "unit_reconciliation_note": (
                "Both user_served_bytes and prefetch_bytes use encrypted_size_bytes (plaintext + 33 B HIMG) "
                "for storage-layer parity; denominator difference vs plaintext is <0.02%."
            ),
            "plan_execution_eviction_policy": (
                "Selected resident keys are protected from eviction during daily plan execution "
                "when unselected eviction candidates exist; reactive user requests use standard LRU."
            ),
            "max_prefetch_ratio_formula": "prefetch_bytes / user_served_bytes <= 0.20 (NFR-03)",
            "planned_daily_budget_policy": (
                f"min(floor({max_prefetch_ratio:.2f} * trailing_{lookback_days}d_completed_avg_daily_user_bytes), "
                "capacity_bytes)"
            ),
            "ranking_score": "predicted_count / encrypted_size_bytes (deterministic tie-break)",
            "modeled_latency_ram_ms": f"{DEFAULT_RAM_BASE_LATENCY_MS} + {DEFAULT_RAM_MS_PER_BYTE} * encrypted_size_bytes",
            "modeled_latency_ipfs_ms": f"{DEFAULT_IPFS_BASE_LATENCY_MS} + {DEFAULT_IPFS_MS_PER_BYTE} * encrypted_size_bytes",
        },
        "strategies": [r.to_dict() for r in final_results],
    }

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        json_path = output_dir / "strategy_comparison.json"
        csv_path = output_dir / "strategy_comparison.csv"
        json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        fieldnames = list(final_results[0].to_dict().keys())
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fieldnames)
            writer.writeheader()
            for r in final_results:
                writer.writerow(r.to_dict())

    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reproducible 5-strategy cache simulator on frozen Lab 1 TEST split (LAB3-08)."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "runtime" / "cache-sim",
        help="Directory to write strategy_comparison.json and strategy_comparison.csv",
    )
    args = parser.parse_args(argv)
    result = run_strategy_simulation(output_dir=args.output_dir)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
