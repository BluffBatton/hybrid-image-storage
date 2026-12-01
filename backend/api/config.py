"""Centralized, fail-closed configuration loading and validation for FastAPI (LAB3-09A).

Reuses Lab 2/3 environment variables without duplicating deployment manifests or secrets.
Never exposes database passwords, RPC API keys, private keys, or session secrets in repr/logs.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from backend.blockchain_client import (
    ALLOWED_NETWORKS,
    LOCAL_CHAIN_ID,
    get_manifest_path,
    load_env_file,
)
from backend.db.connection import resolve_database_url
from backend.db.queries import normalize_eth_address
from backend.ipfs_client import DEFAULT_IPFS_API_URL
from ml.config import DEFAULT_ARTIFACTS_DIR, DEFAULT_TRUSTED_MANIFEST_PATH, REPO_ROOT
from oracle.preparation import DEFAULT_ORACLE_ARTIFACTS_DIR
from oracle.reports import validate_safe_deployment_id
from oracle.service import derive_deployment_id_from_manifest

DEFAULT_CACHE_CAPACITY_BYTES = 64 * 1024 * 1024  # 64 MiB
DEFAULT_AUTH_DOMAIN = "Hybrid Storage"
DEFAULT_AUTH_NONCE_TTL_SECONDS = 300  # 5 minutes (docs/lab3/specification.md §7.1)
DEFAULT_AUTH_SESSION_TTL_SECONDS = 3600  # 1 hour
DEFAULT_INDEXER_POLL_INTERVAL_SECONDS = 3.0
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
DEFAULT_CORS_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1:5173",
    "http://localhost:5173",
)
MIN_AUTH_SECRET_LENGTH = 32

_FORBIDDEN_AUTH_SECRETS: frozenset[str] = frozenset(
    {
        "change_me",
        "change_me_local_session_secret",
        "changeme",
        "default",
        "secret",
        "dev_secret",
        "test_secret",
        "password",
        "replace_me",
    }
)


class ApiConfigError(ValueError):
    """Raised when required FastAPI configuration is missing, weak, or inconsistent."""


def _parse_int(raw: str | None, *, name: str, default: int, min_val: int, max_val: int | None = None) -> int:
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ApiConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < min_val or (max_val is not None and value > max_val):
        bound = f">= {min_val}" if max_val is None else f"in [{min_val}, {max_val}]"
        raise ApiConfigError(f"{name} must be {bound}, got {value}")
    return value


def _validate_auth_secret(raw: str | None) -> str:
    if raw is None:
        raise ApiConfigError(
            "API_AUTH_SECRET is required and must be a high-entropy secret (>= 32 chars) in .env"
        )
    cleaned = raw.strip()
    if len(cleaned) < MIN_AUTH_SECRET_LENGTH:
        raise ApiConfigError(
            f"API_AUTH_SECRET must be at least {MIN_AUTH_SECRET_LENGTH} characters long"
        )
    lowered = cleaned.lower()
    if lowered in _FORBIDDEN_AUTH_SECRETS or lowered.startswith("change_me"):
        raise ApiConfigError(
            "API_AUTH_SECRET cannot use a placeholder or well-known default value"
        )
    if len(set(cleaned)) < 8:
        raise ApiConfigError("API_AUTH_SECRET has insufficient character diversity")
    return cleaned


def _parse_operator_addresses(raw: str | None) -> frozenset[str]:
    if raw is None or not raw.strip():
        return frozenset()
    parsed: set[str] = set()
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            parsed.add(normalize_eth_address(token, "OPERATOR_ADDRESSES"))
        except Exception as exc:
            raise ApiConfigError(f"Invalid Ethereum address in OPERATOR_ADDRESSES: {token!r}") from exc
    return frozenset(parsed)


def _parse_cors_origins(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return DEFAULT_CORS_ORIGINS
    origins: list[str] = []
    for item in raw.split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        if origin == "*":
            raise ApiConfigError("Wildcard '*' CORS origin is forbidden; specify explicit frontend origins")
        if not (origin.startswith("http://") or origin.startswith("https://")):
            raise ApiConfigError(f"Invalid CORS origin {origin!r}; expected http:// or https://")
        origins.append(origin)
    if not origins:
        raise ApiConfigError("API_CORS_ORIGINS cannot be empty when explicitly set")
    return tuple(dict.fromkeys(origins))


def _resolve_repo_path(raw: str | None, *, default: Path, repo_root: Path) -> Path:
    if raw is None or not raw.strip():
        return default.resolve()
    p = Path(raw.strip())
    return (repo_root / p if not p.is_absolute() else p).resolve()


@dataclass(frozen=True)
class ApiConfig:
    """Validated, immutable runtime configuration for the FastAPI application."""

    host: str
    port: int
    workers: int
    network: str
    expected_chain_id: int
    deployment_id: str
    deployment_manifest_path: Path
    expected_image_registry: str
    expected_access_payment: str
    expected_audit_registry: str
    database_url: str = field(repr=False)
    ethereum_rpc_url: str | None = field(repr=False)
    ipfs_api_url: str
    cache_capacity_bytes: int
    cold_storage_dir: Path
    file_keys_dir: Path
    oracle_artifacts_dir: Path
    artifacts_dir: Path
    trusted_manifest_path: Path
    auth_secret: str = field(repr=False)
    auth_domain: str = DEFAULT_AUTH_DOMAIN
    auth_nonce_ttl_seconds: int = DEFAULT_AUTH_NONCE_TTL_SECONDS
    auth_session_ttl_seconds: int = DEFAULT_AUTH_SESSION_TTL_SECONDS
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS
    operator_addresses: frozenset[str] = frozenset()
    repo_root: Path = REPO_ROOT
    allow_degraded_startup: bool = True
    event_indexer_enabled: bool = True
    indexer_poll_interval_seconds: float = DEFAULT_INDEXER_POLL_INTERVAL_SECONDS
    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        repo_root: Path = REPO_ROOT,
        load_dotenv: bool = True,
        allow_degraded_startup: bool = True,
    ) -> ApiConfig:
        """Load and strictly validate ApiConfig from environment variables (and optional .env)."""
        if env is None:
            if load_dotenv:
                load_env_file(repo_root / ".env")
            source: Mapping[str, str] = os.environ
        else:
            source = env

        host = (source.get("API_HOST") or "127.0.0.1").strip()
        if not host:
            raise ApiConfigError("API_HOST must not be empty")
        port = _parse_int(source.get("API_PORT"), name="API_PORT", default=8000, min_val=1, max_val=65535)
        workers = _parse_int(source.get("API_WORKERS"), name="API_WORKERS", default=1, min_val=1, max_val=1)

        network = (source.get("API_NETWORK") or "localhost").strip().lower()
        if network not in ALLOWED_NETWORKS:
            raise ApiConfigError(
                f"Unsupported API_NETWORK={network!r}; allowed: {sorted(ALLOWED_NETWORKS)}"
            )
        expected_chain_id = ALLOWED_NETWORKS[network]
        explicit_chain = source.get("EXPECTED_CHAIN_ID")
        if explicit_chain is not None and explicit_chain.strip():
            parsed_chain = _parse_int(
                explicit_chain, name="EXPECTED_CHAIN_ID", default=expected_chain_id, min_val=1
            )
            if parsed_chain != expected_chain_id:
                raise ApiConfigError(
                    f"EXPECTED_CHAIN_ID={parsed_chain} disagrees with API_NETWORK={network} ({expected_chain_id})"
                )

        manifest_raw = source.get("DEPLOYMENT_MANIFEST_PATH")
        if manifest_raw and manifest_raw.strip():
            manifest_path = _resolve_repo_path(manifest_raw, default=repo_root, repo_root=repo_root)
        else:
            manifest_path = get_manifest_path(repo_root, network)

        if not manifest_path.is_file():
            raise ApiConfigError(
                f"Deployment manifest not found for network={network}: {manifest_path.name}"
            )
        try:
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ApiConfigError(f"Failed to parse deployment manifest {manifest_path.name}: {exc}") from exc

        manifest_chain = int(manifest_data.get("chainId", -1))
        if manifest_chain != expected_chain_id:
            raise ApiConfigError(
                f"Deployment manifest chainId ({manifest_chain}) does not match expected chainId ({expected_chain_id})"
            )

        contracts_cfg = manifest_data.get("contracts")
        if not isinstance(contracts_cfg, Mapping):
            raise ApiConfigError("Deployment manifest missing 'contracts' object")
        try:
            exp_img_reg = normalize_eth_address(
                str(contracts_cfg["ImageRegistry"]["address"]), "ImageRegistry"
            )
            exp_access = normalize_eth_address(
                str(contracts_cfg["AccessPayment"]["address"]), "AccessPayment"
            )
            exp_audit = normalize_eth_address(
                str(contracts_cfg["CacheAuditRegistry"]["address"]), "CacheAuditRegistry"
            )
        except Exception as exc:
            raise ApiConfigError(f"Invalid contract address in deployment manifest: {exc}") from exc

        raw_dep_id = source.get("DEPLOYMENT_ID")
        if raw_dep_id and raw_dep_id.strip():
            deployment_id = validate_safe_deployment_id(raw_dep_id)
        else:
            deployment_id = derive_deployment_id_from_manifest(manifest_path)

        try:
            database_url = resolve_database_url(source.get("DATABASE_URL"))
        except Exception as exc:
            raise ApiConfigError(f"Invalid DATABASE_URL configuration: {exc}") from exc

        raw_rpc = (
            source.get("SEPOLIA_RPC_URL")
            if expected_chain_id != LOCAL_CHAIN_ID
            else source.get("ETHEREUM_RPC_URL")
        )
        ethereum_rpc_url = raw_rpc.strip() if (raw_rpc and raw_rpc.strip()) else None

        ipfs_api_url = (source.get("IPFS_API_URL") or DEFAULT_IPFS_API_URL).strip()
        if not (ipfs_api_url.startswith("http://") or ipfs_api_url.startswith("https://")):
            raise ApiConfigError("IPFS_API_URL must start with http:// or https://")

        cache_capacity_bytes = _parse_int(
            source.get("CACHE_CAPACITY_BYTES"),
            name="CACHE_CAPACITY_BYTES",
            default=DEFAULT_CACHE_CAPACITY_BYTES,
            min_val=1024,
        )
        auth_secret = _validate_auth_secret(source.get("API_AUTH_SECRET"))
        auth_domain = (source.get("API_AUTH_DOMAIN") or DEFAULT_AUTH_DOMAIN).strip() or DEFAULT_AUTH_DOMAIN
        auth_nonce_ttl = _parse_int(
            source.get("API_AUTH_NONCE_TTL_SECONDS"),
            name="API_AUTH_NONCE_TTL_SECONDS",
            default=DEFAULT_AUTH_NONCE_TTL_SECONDS,
            min_val=60,
            max_val=900,
        )
        auth_session_ttl = _parse_int(
            source.get("API_SESSION_TTL_SECONDS"),
            name="API_SESSION_TTL_SECONDS",
            default=DEFAULT_AUTH_SESSION_TTL_SECONDS,
            min_val=60,
            max_val=86_400,
        )

        cors_origins = _parse_cors_origins(source.get("API_CORS_ORIGINS"))
        operator_addresses = _parse_operator_addresses(source.get("OPERATOR_ADDRESSES"))

        cold_storage_dir = _resolve_repo_path(
            source.get("COLD_STORAGE_DIR"),
            default=repo_root / "runtime" / "cold",
            repo_root=repo_root,
        )
        file_keys_dir = _resolve_repo_path(
            source.get("FILE_KEYS_DIR"),
            default=repo_root / "runtime" / "keys",
            repo_root=repo_root,
        )
        oracle_artifacts_dir = _resolve_repo_path(
            source.get("ORACLE_ARTIFACTS_DIR"),
            default=DEFAULT_ORACLE_ARTIFACTS_DIR,
            repo_root=repo_root,
        )
        trusted_manifest_path = _resolve_repo_path(
            source.get("ML_TRUSTED_MANIFEST_PATH"),
            default=DEFAULT_TRUSTED_MANIFEST_PATH,
            repo_root=repo_root,
        )
        artifacts_dir = _resolve_repo_path(
            source.get("ML_ARTIFACTS_DIR"),
            default=DEFAULT_ARTIFACTS_DIR,
            repo_root=repo_root,
        )

        indexer_poll_interval = _parse_int(
            source.get("INDEXER_POLL_INTERVAL_SECONDS"),
            name="INDEXER_POLL_INTERVAL_SECONDS",
            default=int(DEFAULT_INDEXER_POLL_INTERVAL_SECONDS),
            min_val=1,
            max_val=60,
        )
        event_indexer_enabled = (
            (source.get("EVENT_INDEXER_ENABLED") or "true").strip().lower() not in _FALSE_VALUES
        )

        return cls(
            host=host,
            port=port,
            workers=workers,
            network=network,
            expected_chain_id=expected_chain_id,
            deployment_id=deployment_id,
            deployment_manifest_path=manifest_path,
            expected_image_registry=exp_img_reg,
            expected_access_payment=exp_access,
            expected_audit_registry=exp_audit,
            database_url=database_url,
            ethereum_rpc_url=ethereum_rpc_url,
            ipfs_api_url=ipfs_api_url,
            cache_capacity_bytes=cache_capacity_bytes,
            cold_storage_dir=cold_storage_dir,
            file_keys_dir=file_keys_dir,
            oracle_artifacts_dir=oracle_artifacts_dir,
            artifacts_dir=artifacts_dir,
            trusted_manifest_path=trusted_manifest_path,
            auth_secret=auth_secret,
            auth_domain=auth_domain,
            auth_nonce_ttl_seconds=auth_nonce_ttl,
            auth_session_ttl_seconds=auth_session_ttl,
            cors_origins=cors_origins,
            operator_addresses=operator_addresses,
            repo_root=repo_root,
            allow_degraded_startup=allow_degraded_startup,
            event_indexer_enabled=event_indexer_enabled,
            indexer_poll_interval_seconds=float(indexer_poll_interval),
        )
