"""Live read-only health probes for Hybrid Storage subsystems (LAB3-09A).

Never returns fabricated 'healthy' statuses, never mutates DB/cache/chain state, and
never leaks database passwords, private keys, secret RPC URLs, or absolute local paths.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from web3 import Web3

from backend.api.config import ApiConfig
from backend.api.schemas import (
    ApiComponentHealth,
    EthereumComponentHealth,
    HealthComponents,
    HealthResponse,
    IpfsComponentHealth,
    MlModelComponentHealth,
    OracleComponentHealth,
    PostgresComponentHealth,
)
from backend.blockchain_client import (
    DeploymentContext,
    get_active_oracle,
    load_deployment,
)
from backend.cache.ram_cache import RAMCache
from backend.db.connection import check_database_health
from backend.ipfs_client import ipfs_version
from ml.inference import DemandForecaster
from oracle.service import OracleService

LOGGER = logging.getLogger("hybrid_storage.api.health")

HEALTH_PROBE_TIMEOUT_SECONDS = 2.0


def _probe_postgresql(
    config: ApiConfig,
    *,
    db_health_fn: Callable[[str], dict[str, Any]] = check_database_health,
) -> PostgresComponentHealth:
    t0 = time.perf_counter()
    try:
        result = db_health_fn(config.database_url)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if isinstance(result, dict) and bool(result.get("database")) and bool(result.get("version")):
            return PostgresComponentHealth(status="healthy", latency_ms=latency_ms)
        return PostgresComponentHealth(
            status="unavailable",
            latency_ms=latency_ms,
            detail="PostgreSQL health check returned invalid response",
        )
    except Exception as exc:
        LOGGER.warning("PostgreSQL health probe failed: %s", type(exc).__name__)
        return PostgresComponentHealth(
            status="unavailable",
            detail="PostgreSQL database unreachable",
        )


def _probe_ipfs(
    config: ApiConfig,
    *,
    ipfs_version_fn: Callable[..., str] = ipfs_version,
) -> IpfsComponentHealth:
    t0 = time.perf_counter()
    try:
        version = ipfs_version_fn(config.ipfs_api_url, timeout=HEALTH_PROBE_TIMEOUT_SECONDS)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return IpfsComponentHealth(status="healthy", version=str(version), latency_ms=latency_ms)
    except Exception as exc:
        LOGGER.warning("IPFS health probe failed: %s", type(exc).__name__)
        return IpfsComponentHealth(
            status="unavailable",
            detail="IPFS Kubo API unreachable",
        )


def _public_contracts_map(config: ApiConfig) -> dict[str, str]:
    return {
        "ImageRegistry": Web3.to_checksum_address(config.expected_image_registry),
        "AccessPayment": Web3.to_checksum_address(config.expected_access_payment),
        "CacheAuditRegistry": Web3.to_checksum_address(config.expected_audit_registry),
    }


def _probe_ethereum(
    config: ApiConfig,
    deployment_ctx: DeploymentContext | None,
    *,
    load_deployment_fn: Callable[..., DeploymentContext] = load_deployment,
) -> tuple[EthereumComponentHealth, DeploymentContext | None]:
    public_contracts = _public_contracts_map(config)
    t0 = time.perf_counter()
    active_ctx = deployment_ctx

    try:
        if active_ctx is None:
            active_ctx = load_deployment_fn(
                config.deployment_manifest_path,
                config.repo_root,
                rpc_url=config.ethereum_rpc_url,
                timeout=HEALTH_PROBE_TIMEOUT_SECONDS,
                load_env_signers=False,
            )

        actual_chain_id = int(active_ctx.w3.eth.chain_id)
        block_number = int(active_ctx.w3.eth.block_number)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if actual_chain_id != int(config.expected_chain_id):
            return (
                EthereumComponentHealth(
                    status="degraded",
                    network=config.network,
                    expected_chain_id=config.expected_chain_id,
                    actual_chain_id=actual_chain_id,
                    deployment_id=config.deployment_id,
                    block_number=block_number,
                    contracts=public_contracts,
                    latency_ms=latency_ms,
                    detail="Connected RPC chainId does not match expected network",
                ),
                None,
            )

        # Verify expected contract addresses still have deployed bytecode (detects Hardhat reset!).
        for name, expected_addr in (
            ("ImageRegistry", config.expected_image_registry),
            ("AccessPayment", config.expected_access_payment),
            ("CacheAuditRegistry", config.expected_audit_registry),
        ):
            checksum = Web3.to_checksum_address(expected_addr)
            code = active_ctx.w3.eth.get_code(checksum)
            if not code:
                return (
                    EthereumComponentHealth(
                        status="degraded",
                        network=config.network,
                        expected_chain_id=config.expected_chain_id,
                        actual_chain_id=actual_chain_id,
                        deployment_id=config.deployment_id,
                        block_number=block_number,
                        contracts=public_contracts,
                        latency_ms=latency_ms,
                        detail=f"Contract bytecode missing for {name} on active RPC",
                    ),
                    None,
                )

        return (
            EthereumComponentHealth(
                status="healthy",
                network=config.network,
                expected_chain_id=config.expected_chain_id,
                actual_chain_id=actual_chain_id,
                deployment_id=config.deployment_id,
                block_number=block_number,
                contracts=public_contracts,
                latency_ms=latency_ms,
            ),
            active_ctx,
        )
    except Exception as exc:
        LOGGER.warning("Ethereum RPC health probe failed: %s", type(exc).__name__)
        return (
            EthereumComponentHealth(
                status="unavailable",
                network=config.network,
                expected_chain_id=config.expected_chain_id,
                actual_chain_id=None,
                deployment_id=config.deployment_id,
                block_number=None,
                contracts=public_contracts,
                detail="Ethereum RPC unreachable or deployment unavailable",
            ),
            None,
        )


def _probe_ml_model(forecaster: DemandForecaster | None) -> MlModelComponentHealth:
    if forecaster is None:
        return MlModelComponentHealth(
            status="unavailable",
            sha256_verified=False,
            detail="Verified ML model not loaded; cache operates in reactive LRU fallback",
        )
    return MlModelComponentHealth(
        status="healthy",
        model_id=forecaster.model_id,
        config_id=forecaster.config_id,
        algorithm=forecaster.algorithm,
        model_sha256=forecaster.model_sha256,
        sha256_verified=True,
    )


def _probe_oracle(
    *,
    deployment_ctx: DeploymentContext | None,
    forecaster: DemandForecaster | None,
    oracle_service: OracleService | None,
    eth_status: str,
) -> OracleComponentHealth:
    if eth_status != "healthy" or deployment_ctx is None:
        return OracleComponentHealth(
            status="unavailable",
            signer_ready=False,
            detail="Oracle unavailable while Ethereum RPC is not healthy",
        )
    if forecaster is None:
        return OracleComponentHealth(
            status="unavailable",
            signer_ready=False,
            detail="Oracle unavailable while verified ML model is not loaded",
        )

    try:
        active_oracle = get_active_oracle(deployment_ctx)
        is_paused = bool(deployment_ctx.cache_audit_registry.functions.paused().call())
    except Exception as exc:
        LOGGER.warning("Oracle on-chain health probe failed: %s", type(exc).__name__)
        return OracleComponentHealth(
            status="unavailable",
            signer_ready=False,
            detail="Failed to query CacheAuditRegistry state",
        )

    signer_ready = oracle_service is not None
    if is_paused:
        return OracleComponentHealth(
            status="degraded",
            active_oracle=active_oracle,
            contract_paused=True,
            signer_ready=signer_ready,
            detail="CacheAuditRegistry is currently paused",
        )
    if not signer_ready:
        return OracleComponentHealth(
            status="degraded",
            active_oracle=active_oracle,
            contract_paused=False,
            signer_ready=False,
            detail="Oracle signer not configured for local publication",
        )
    return OracleComponentHealth(
        status="healthy",
        active_oracle=active_oracle,
        contract_paused=False,
        signer_ready=True,
    )


def evaluate_system_health(
    *,
    config: ApiConfig,
    ram_cache: RAMCache,
    started_at: datetime,
    forecaster: DemandForecaster | None,
    deployment_ctx: DeploymentContext | None,
    oracle_service: OracleService | None,
    db_health_fn: Callable[[str], dict[str, Any]] = check_database_health,
    ipfs_version_fn: Callable[..., str] = ipfs_version,
    load_deployment_fn: Callable[..., DeploymentContext] = load_deployment,
) -> tuple[HealthResponse, int]:
    """Run live read-only checks across all subsystems and return (HealthResponse, http_status_code).

    HTTP contract:
    - 200 OK with status="healthy": all core subsystems healthy.
    - 200 OK with status="degraded": API and PostgreSQL are healthy, one or more auxiliary
      subsystems (IPFS, Ethereum RPC, ML model, or Oracle) are degraded or unavailable.
    - 503 Service Unavailable with status="unavailable": critical PostgreSQL backend is unreachable.
    """
    now_utc = datetime.now(timezone.utc)
    uptime = max(0.0, round((now_utc - started_at).total_seconds(), 2))
    cache_stats = ram_cache.stats()

    api_health = ApiComponentHealth(
        status="healthy",
        workers=config.workers,
        uptime_seconds=uptime,
        ram_cache_capacity_bytes=cache_stats.capacity_bytes,
        ram_cache_used_bytes=cache_stats.used_bytes,
        ram_cache_reserved_bytes=cache_stats.reserved_bytes,
        ram_cache_entry_count=cache_stats.entry_count,
    )
    pg_health = _probe_postgresql(config, db_health_fn=db_health_fn)
    ipfs_health = _probe_ipfs(config, ipfs_version_fn=ipfs_version_fn)
    eth_health, live_ctx = _probe_ethereum(
        config,
        deployment_ctx,
        load_deployment_fn=load_deployment_fn,
    )
    ml_health = _probe_ml_model(forecaster)
    oracle_health = _probe_oracle(
        deployment_ctx=live_ctx,
        forecaster=forecaster,
        oracle_service=oracle_service,
        eth_status=eth_health.status,
    )

    if pg_health.status != "healthy":
        overall = "unavailable"
        http_status = 503
    elif all(
        c.status == "healthy"
        for c in (pg_health, ipfs_health, eth_health, ml_health, oracle_health)
    ):
        overall = "healthy"
        http_status = 200
    else:
        overall = "degraded"
        http_status = 200

    payload = HealthResponse(
        status=overall,
        checked_at=now_utc,
        network=config.network,
        chain_id=config.expected_chain_id,
        deployment_id=config.deployment_id,
        components=HealthComponents(
            api=api_health,
            postgresql=pg_health,
            ipfs=ipfs_health,
            ethereum_rpc=eth_health,
            ml_model=ml_health,
            oracle=oracle_health,
        ),
    )
    return payload, http_status
