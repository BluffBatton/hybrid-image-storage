"""RAMCache operational analytics, 5-strategy simulation export, Cache Planner execution, and clear routes (LAB3-09C)."""

from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Response, status

from backend.api.auth import AuthenticatedPrincipal
from backend.api.config import ApiConfig
from backend.api.images import ImageApiError, get_scoped_cold_dir, get_scoped_keys_dir
from backend.api.schemas import (
    VALIDATION_ERROR_DOC,
    CacheAnalyticsResponse,
    CacheClearResponse,
    CachePlanExecuteResponse,
    DailyUserDownloads,
    DeliverySourceBreakdown,
    ErrorResponse,
    ExecuteCachePlanRequest,
    RamCacheTelemetryResponse,
)
from backend.cache.planner import CachePlannerError, run_cache_plan_and_prefetch
from backend.cache.simulator import (
    EXPECTED_TEST_PREDICTIONS_CSV_SHA256,
    run_strategy_simulation,
)
from backend.db import get_connection
from backend.db.queries import _normalize_row, _normalize_rows
from ml.inference import DemandForecaster

LOGGER = logging.getLogger("hybrid_storage.api.cache")
_DAILY_DOWNLOAD_DAYS = 14

_SIMULATION_CSV_COLUMNS: tuple[str, ...] = (
    "strategy_id",
    "display_name",
    "model_id",
    "user_requests",
    "cache_hits",
    "cache_misses",
    "hit_rate",
    "avg_latency_ms",
    "p95_latency_ms",
    "user_served_bytes",
    "planned_prefetch_budget_total_bytes",
    "prefetch_bytes",
    "prefetch_bytes_ratio",
    "evictions",
    "max_used_bytes",
    "max_total_bytes",
    "capacity_violations",
    "latency_improvement_vs_lru_pct",
    "nfr03_latency_pass",
    "nfr03_overhead_pass",
    "nfr03_pass",
    "nfr04_pass",
)


def _stats_to_response(ram_cache: Any) -> RamCacheTelemetryResponse:
    s = ram_cache.stats()
    return RamCacheTelemetryResponse(
        capacity_bytes=s.capacity_bytes,
        used_bytes=s.used_bytes,
        reserved_bytes=s.reserved_bytes,
        available_bytes=s.available_bytes,
        entry_count=s.entry_count,
        active_reservations=s.active_reservations,
        hits=s.hits,
        misses=s.misses,
        hit_rate=s.hit_rate,
        evictions=s.evictions,
        puts=s.puts,
        rejected_oversize=s.rejected_oversize,
        max_used_bytes=s.max_used_bytes,
        max_total_bytes=s.max_total_bytes,
        capacity_violations=s.capacity_violations,
    )


def _load_or_compute_verified_simulation(config: ApiConfig) -> dict[str, Any]:
    """Load verified LAB3-08R simulation JSON artifact or reproducibly recompute from frozen inputs."""
    sim_json_path: Path = config.repo_root / "runtime" / "cache-sim" / "strategy_comparison.json"
    if sim_json_path.is_file():
        try:
            data = json.loads(sim_json_path.read_text(encoding="utf-8"))
            prov = data.get("provenance", {})
            if (
                data.get("schema_version") == "1.1"
                and prov.get("trusted_sha256_verified") is True
                and str(prov.get("test_predictions_csv_sha256", "")).lower()
                == EXPECTED_TEST_PREDICTIONS_CSV_SHA256
                and isinstance(data.get("strategies"), list)
                and len(data["strategies"]) == 5
            ):
                return data
        except Exception as exc:
            LOGGER.warning("Cached strategy_comparison.json invalid; recomputing: %s", type(exc).__name__)

    try:
        return run_strategy_simulation(artifacts_dir=config.artifacts_dir)
    except Exception as exc:
        LOGGER.warning("Strategy simulation unavailable: %s", type(exc).__name__)
        raise ImageApiError(
            "Verified cache strategy simulation results are unavailable",
            code="simulation_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc


def _simulation_to_csv(sim_data: dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(_SIMULATION_CSV_COLUMNS), lineterminator="\n")
    writer.writeheader()
    for strategy in sim_data.get("strategies", []):
        row = {col: strategy.get(col, "") for col in _SIMULATION_CSV_COLUMNS}
        if row["model_id"] is None:
            row["model_id"] = ""
        writer.writerow(row)
    return buf.getvalue()


def _sanitize_plan_items(items: Any) -> list[dict[str, Any]]:
    """Strip any filesystem paths or raw exception internals from planner items before HTTP return."""
    sanitized: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        clean = {
            k: v
            for k, v in raw.items()
            if k not in {"cold_path", "staging_key_path", "keys_dir"}
        }
        if "error" in clean and clean["error"]:
            clean["error"] = "Prefetch transfer or verification failed"
        for identifier in ("image_id", "forecast_id"):
            if clean.get(identifier) is not None:
                clean[identifier] = str(clean[identifier])
        sanitized.append(clean)
    return sanitized


def build_cache_router(
    *,
    get_app_state_dep: Callable[..., Any],
    require_operator_dep: Callable[..., AuthenticatedPrincipal],
) -> APIRouter:
    """Create the LAB3-09C Cache Analytics, Simulation, Planner, and Clear FastAPI router."""
    router = APIRouter(prefix="/api/cache", tags=["Cache"])

    @router.get(
        "/analytics",
        summary="Live operational RAMCache and access_log telemetry (active deployment scope)",
        response_model=CacheAnalyticsResponse,
        responses={
            503: {"model": ErrorResponse, "description": "Database unavailable."},
        },
    )
    def api_cache_analytics(state: Any = Depends(get_app_state_dep)) -> CacheAnalyticsResponse:
        config: ApiConfig = state.config
        ram_stats = _stats_to_response(state.ram_cache)
        today = datetime.now(timezone.utc).date()
        first_day = today - timedelta(days=_DAILY_DOWNLOAD_DAYS - 1)
        scope = (config.expected_chain_id, config.deployment_id, config.expected_image_registry)

        try:
            with get_connection(config.database_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT request_type, status, source,
                               COUNT(*) AS cnt,
                               COALESCE(SUM(bytes_served), 0) AS total_bytes
                        FROM access_log
                        WHERE chain_id = %s
                          AND deployment_id = %s
                          AND registry_address = %s
                        GROUP BY request_type, status, source
                        """,
                        (
                            config.expected_chain_id,
                            config.deployment_id,
                            config.expected_image_registry,
                        ),
                    )
                    agg_rows = cur.fetchall()
                    cur.execute(
                        """
                        SELECT (timestamp AT TIME ZONE 'UTC')::date AS utc_date, COUNT(*) AS downloads
                        FROM access_log
                        WHERE chain_id = %s AND deployment_id = %s AND registry_address = %s
                          AND request_type = 'user' AND status = 'success'
                          AND timestamp >= (%s::date::timestamp AT TIME ZONE 'UTC')
                          AND timestamp < (%s::date::timestamp AT TIME ZONE 'UTC')
                        GROUP BY utc_date
                        """,
                        (*scope, first_day, today + timedelta(days=1)),
                    )
                    daily_counts = {row["utc_date"]: int(row["downloads"]) for row in _normalize_rows(cur.fetchall())}
                    cur.execute(
                        """
                        SELECT *
                        FROM cache_plans
                        WHERE chain_id = %s
                          AND deployment_id = %s
                          AND registry_address = %s
                        ORDER BY created_at DESC, plan_id DESC
                        LIMIT 1
                        """,
                        (
                            config.expected_chain_id,
                            config.deployment_id,
                            config.expected_image_registry,
                        ),
                    )
                    latest_plan_row = _normalize_row(cur.fetchone())
        except Exception as exc:
            LOGGER.warning("Database error aggregating cache analytics: %s", type(exc).__name__)
            raise ImageApiError(
                "Cache telemetry database temporarily unavailable",
                code="database_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        total_user = 0
        success_user = 0
        denied_user = 0
        error_user = 0
        user_served_bytes = 0
        prefetch_requests = 0
        prefetch_bytes = 0
        sources: dict[str, DeliverySourceBreakdown] = {
            "ram_cache": DeliverySourceBreakdown(requests=0, bytes_served=0),
            "ipfs": DeliverySourceBreakdown(requests=0, bytes_served=0),
            "cold_storage": DeliverySourceBreakdown(requests=0, bytes_served=0),
        }

        for r in agg_rows:
            rtype = str(r["request_type"])
            st = str(r["status"])
            src = str(r["source"])
            cnt = int(r["cnt"])
            b = int(r["total_bytes"])
            if rtype == "user":
                total_user += cnt
                if st == "success":
                    success_user += cnt
                    user_served_bytes += b
                    if src in sources:
                        sources[src] = DeliverySourceBreakdown(
                            requests=sources[src].requests + cnt,
                            bytes_served=sources[src].bytes_served + b,
                        )
                elif st == "denied":
                    denied_user += cnt
                elif st == "error":
                    error_user += cnt
            elif rtype == "prefetch":
                prefetch_requests += cnt
                if st == "success":
                    prefetch_bytes += b

        prefetch_ratio = (float(prefetch_bytes) / float(user_served_bytes)) if user_served_bytes > 0 else 0.0

        latest_plan_summary: dict[str, Any] | None = None
        if latest_plan_row is not None:
            latest_plan_summary = {
                "plan_id": str(latest_plan_row["plan_id"]),
                "mode": str(latest_plan_row["mode"]),
                "forecast_date": latest_plan_row["forecast_date"].isoformat()
                if hasattr(latest_plan_row["forecast_date"], "isoformat")
                else str(latest_plan_row["forecast_date"]),
                "status": str(latest_plan_row["status"]),
                "fallback_mode": bool(latest_plan_row["fallback_mode"]),
                "fallback_reason": latest_plan_row.get("fallback_reason"),
                "capacity_bytes": int(latest_plan_row["capacity_bytes"]),
                "prefetch_budget_bytes": int(latest_plan_row["prefetch_budget_bytes"]),
                "item_count": len(latest_plan_row.get("items_json") or []),
                "created_at": latest_plan_row["created_at"].isoformat()
                if hasattr(latest_plan_row["created_at"], "isoformat")
                else str(latest_plan_row["created_at"]),
            }

        return CacheAnalyticsResponse(
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
            ram_cache=ram_stats,
            total_user_requests=total_user,
            successful_user_requests=success_user,
            denied_user_requests=denied_user,
            error_user_requests=error_user,
            user_served_bytes=user_served_bytes,
            delivery_sources=sources,
            prefetch_requests=prefetch_requests,
            prefetch_bytes_served=prefetch_bytes,
            actual_prefetch_ratio=round(prefetch_ratio, 6),
            latest_plan=latest_plan_summary,
            daily_user_downloads=[
                DailyUserDownloads(utc_date=day, successful_downloads=daily_counts.get(day, 0))
                for day in (first_day + timedelta(days=i) for i in range(_DAILY_DOWNLOAD_DAYS))
            ],
            cached_image_ids_lru=[
                str(key.image_id) for key in state.ram_cache.keys_lru_order()
                if (key.chain_id, key.deployment_id, key.registry_address) == scope
            ],
        )

    @router.get(
        "/simulation",
        summary="Return verified 5-strategy offline TEST simulation results (JSON or CSV)",
        responses={
            422: VALIDATION_ERROR_DOC,
            200: {
                "content": {
                    "application/json": {},
                    "text/csv": {},
                },
                "description": "Verified LAB3-08R 5-strategy simulation comparison (JSON or CSV).",
            },
            503: {"model": ErrorResponse, "description": "Simulation artifacts unavailable."},
        },
    )
    def api_cache_simulation(
        format: Literal["json", "csv"] = Query(default="json", description="Output format: json or csv."),
        state: Any = Depends(get_app_state_dep),
    ) -> Any:
        sim_data = _load_or_compute_verified_simulation(state.config)
        if format == "csv":
            csv_body = _simulation_to_csv(sim_data)
            return Response(
                content=csv_body,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="strategy_comparison.csv"'},
            )
        return sim_data

    @router.post(
        "/plan/execute",
        summary="Execute predictive ML Cache Planner + sequential prefetching or LRU fallback (Operator only)",
        response_model=CachePlanExecuteResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Invalid mode or forecast_date."},
            401: {"model": ErrorResponse, "description": "Valid Bearer token required."},
            403: {"model": ErrorResponse, "description": "Operator privileges required."},
            503: {"model": ErrorResponse, "description": "Database unavailable."},
        },
    )
    def api_execute_cache_plan(
        payload: ExecuteCachePlanRequest,
        _operator: AuthenticatedPrincipal = Depends(require_operator_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> CachePlanExecuteResponse:
        config: ApiConfig = state.config
        now_utc = datetime.now(timezone.utc)
        target_date = payload.forecast_date or now_utc.date()

        if payload.mode == "live_runtime" and target_date > now_utc.date():
            raise ImageApiError(
                "live_runtime forecast_date cannot be in the future",
                code="future_forecast_date",
                status_code=400,
            )
        if payload.mode == "synthetic_demo" and payload.forecast_date is None:
            raise ImageApiError(
                "synthetic_demo requires an explicit forecast_date within VAL_SELECT (2026-10-05..2026-10-11)",
                code="missing_forecast_date",
                status_code=400,
            )

        def _missing_forecaster_loader() -> DemandForecaster:
            raise RuntimeError("Verified ML production model is unavailable; falling back to reactive LRU")

        try:
            result = run_cache_plan_and_prefetch(
                database_url=config.database_url,
                cache=state.ram_cache,
                chain_id=config.expected_chain_id,
                deployment_id=config.deployment_id,
                registry_address=config.expected_image_registry,
                forecast_date=target_date,
                mode=payload.mode,
                ipfs_cat_fn=lambda cid: state.ipfs_cat_fn(cid, api_url=config.ipfs_api_url),
                cold_dir=get_scoped_cold_dir(config),
                keys_dir=get_scoped_keys_dir(config),
                forecaster=state.forecaster if isinstance(state.forecaster, DemandForecaster) else None,
                forecaster_loader=_missing_forecaster_loader if state.forecaster is None else None,
                artifacts_dir=config.artifacts_dir,
                trusted_manifest_path=config.trusted_manifest_path,
                explicit_prefetch_budget_bytes=payload.explicit_prefetch_budget_bytes,
                require_full_history=payload.require_full_history,
                now=now_utc,
            )
        except CachePlannerError as exc:
            raise ImageApiError(str(exc), code="cache_planner_error", status_code=400) from exc
        except Exception as exc:
            LOGGER.warning("Cache Planner execution error: %s", type(exc).__name__)
            raise ImageApiError(
                "Cache planner execution failed",
                code="cache_planner_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        return CachePlanExecuteResponse(
            plan_id=int(result.plan_row["plan_id"]),
            mode=result.mode,  # type: ignore[arg-type]
            forecast_date=result.forecast_date,
            status=str(result.plan_row["status"]),
            model_sha256=result.model_sha256,
            fallback_mode=bool(result.fallback_mode),
            fallback_reason=result.fallback_reason,
            capacity_bytes=int(result.capacity_bytes),
            daily_budget_cap_bytes=int(result.daily_budget_cap_bytes),
            daily_budget_previously_consumed_bytes=int(result.daily_budget_previously_consumed_bytes),
            planned_prefetch_budget_bytes=int(result.planned_prefetch_budget_bytes),
            budget_source=str(result.budget_source),
            trailing_avg_daily_user_bytes=float(result.trailing_avg_daily_user_bytes),
            actual_prefetch_bytes_transferred=int(result.actual_prefetch_bytes_transferred),
            actual_prefetch_bytes_cached=int(result.actual_prefetch_bytes_cached),
            actual_prefetch_bytes_charged=int(result.actual_prefetch_bytes_charged),
            items=_sanitize_plan_items(result.items),
        )

    @router.delete(
        "/clear",
        summary="Clear in-process RAMCache entries for active scope (preserves reservations, DB, budget, and storage)",
        response_model=CacheClearResponse,
        responses={
            401: {"model": ErrorResponse, "description": "Valid Bearer token required."},
            403: {"model": ErrorResponse, "description": "Operator privileges required."},
        },
    )
    def api_clear_cache(
        _operator: AuthenticatedPrincipal = Depends(require_operator_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> CacheClearResponse:
        config: ApiConfig = state.config
        cleared = 0
        # Evict strictly ready entries belonging to active deployment scope while preserving
        # active reservations, single-flight waiters, IPFS, Cold, keys, and PostgreSQL budgets.
        for key in state.ram_cache.keys_lru_order():
            if (
                key.chain_id == config.expected_chain_id
                and key.deployment_id == config.deployment_id
                and key.registry_address == config.expected_image_registry
            ):
                if state.ram_cache.delete(key):
                    cleared += 1
        return CacheClearResponse(
            cleared_entries=cleared,
            ram_cache=_stats_to_response(state.ram_cache),
        )

    return router
