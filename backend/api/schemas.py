"""Typed Pydantic v2 schemas for LAB3-09A (Health, Auth), LAB3-09B (Images), and LAB3-09C (ML, Cache, Oracle, Audit)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer, WithJsonSchema

from backend.db import UINT256_MAX

JS_SAFE_INTEGER = (1 << 53) - 1
BIGINT_MAX = (1 << 63) - 1


def _parse_identifier(value: Any) -> int:
    if isinstance(value, str) and len(value) <= 78 and value.isascii() and value.isdecimal():
        return int(value)
    if type(value) is int and value <= JS_SAFE_INTEGER:
        return value
    raise ValueError("Use a decimal string for an identifier outside JavaScript's safe integer range")


JsonIdentifier = Annotated[
    int,
    PlainSerializer(str, return_type=str),
    WithJsonSchema({"type": "string", "pattern": "^(0|[1-9][0-9]*)$"}, mode="serialization"),
]
Uint256IdentifierInput = Annotated[
    int, BeforeValidator(_parse_identifier, json_schema_input_type=int | str), Field(ge=1, le=UINT256_MAX)
]
BigintIdentifierInput = Annotated[
    int, BeforeValidator(_parse_identifier, json_schema_input_type=int | str), Field(ge=1, le=BIGINT_MAX)
]


class ErrorResponse(BaseModel):
    """Uniform sanitized HTTP error payload (never leaks secrets, stack traces, or local paths)."""

    detail: str = Field(..., description="Human-readable safe error message.")
    code: str = Field(..., description="Stable machine-readable error code.")


VALIDATION_ERROR_DOC = {"model": ErrorResponse, "description": "Invalid request parameters or payload."}


class ApiComponentHealth(BaseModel):
    status: Literal["healthy"] = "healthy"
    workers: int = Field(..., description="Configured Uvicorn worker count (strictly 1 for in-process RAMCache).")
    uptime_seconds: float = Field(..., ge=0.0)
    ram_cache_capacity_bytes: int = Field(..., gt=0)
    ram_cache_used_bytes: int = Field(..., ge=0)
    ram_cache_reserved_bytes: int = Field(..., ge=0)
    ram_cache_entry_count: int = Field(..., ge=0)


class PostgresComponentHealth(BaseModel):
    status: Literal["healthy", "unavailable"]
    latency_ms: float | None = Field(default=None, ge=0.0)
    detail: str | None = None


class IpfsComponentHealth(BaseModel):
    status: Literal["healthy", "unavailable"]
    version: str | None = None
    latency_ms: float | None = Field(default=None, ge=0.0)
    detail: str | None = None


class EthereumComponentHealth(BaseModel):
    status: Literal["healthy", "degraded", "unavailable"]
    network: str
    expected_chain_id: int
    actual_chain_id: int | None = None
    deployment_id: str
    block_number: int | None = None
    contracts: dict[str, str] = Field(
        default_factory=dict,
        description="Public contract addresses configured for the active deployment scope.",
    )
    latency_ms: float | None = Field(default=None, ge=0.0)
    detail: str | None = None


class MlModelComponentHealth(BaseModel):
    status: Literal["healthy", "unavailable"]
    model_id: str | None = None
    config_id: str | None = None
    algorithm: str | None = None
    model_sha256: str | None = None
    sha256_verified: bool = False
    detail: str | None = None


class OracleComponentHealth(BaseModel):
    status: Literal["healthy", "degraded", "unavailable"]
    active_oracle: str | None = None
    contract_paused: bool | None = None
    signer_ready: bool = False
    detail: str | None = None


class HealthComponents(BaseModel):
    api: ApiComponentHealth
    postgresql: PostgresComponentHealth
    ipfs: IpfsComponentHealth
    ethereum_rpc: EthereumComponentHealth
    ml_model: MlModelComponentHealth
    oracle: OracleComponentHealth


class HealthResponse(BaseModel):
    """Read-only live health report across all Hybrid Storage subsystems."""

    status: Literal["healthy", "degraded", "unavailable"]
    checked_at: datetime
    network: str
    chain_id: int
    deployment_id: str
    components: HealthComponents


class NonceResponse(BaseModel):
    """Single-use EIP-191 sign-in challenge bound to wallet, chainId, and deployment scope."""

    address: str = Field(..., description="Checksummed Ethereum address the nonce is bound to.")
    chain_id: int = Field(..., description="Expected EVM chainId.")
    deployment_id: str = Field(..., description="Active deployment scope identifier.")
    nonce: str = Field(..., description="Cryptographically random single-use nonce (5 min TTL).")
    message: str = Field(..., description="Exact canonical EIP-191 sign-in message to sign in the wallet.")
    issued_at: datetime = Field(..., description="UTC timestamp when the nonce was issued.")
    expires_at: datetime = Field(..., description="UTC timestamp when the nonce expires.")


class VerifyAuthRequest(BaseModel):
    """Signed EIP-191 challenge payload submitted to obtain a Bearer session token."""

    model_config = ConfigDict(extra="forbid")

    address: str = Field(..., min_length=42, max_length=42, description="0x-prefixed Ethereum wallet address.")
    signature: str = Field(..., min_length=130, max_length=134, description="0x-prefixed 65-byte EIP-191 hex signature.")
    nonce: str = Field(..., min_length=16, max_length=128, description="Single-use nonce previously issued by /api/auth/nonce.")


class VerifyAuthResponse(BaseModel):
    """Signed Bearer session token and live resolved roles after EIP-191 verification."""

    access_token: str = Field(..., description="HS256-signed Bearer session token.")
    token_type: Literal["bearer"] = "bearer"
    expires_at: datetime = Field(..., description="UTC expiration timestamp of the session token.")
    address: str = Field(..., description="Checksummed authenticated Ethereum address.")
    chain_id: int
    deployment_id: str
    roles: list[Literal["user", "owner", "operator"]] = Field(
        ...,
        description="Live roles resolved by server/blockchain. 'owner' is contextual to owned images.",
    )
    is_operator: bool
    has_owned_images: bool


class AuthMeResponse(BaseModel):
    """Current authenticated wallet profile with freshly resolved live server/on-chain roles."""

    address: str = Field(..., description="Checksummed authenticated Ethereum address.")
    chain_id: int
    deployment_id: str
    roles: list[Literal["user", "owner", "operator"]]
    is_operator: bool
    has_owned_images: bool
    session_expires_at: datetime


# ---------------------------------------------------------------------------
# LAB3-09B: Images, Non-Custodial Upload (prepare/confirm), Integrity
# ---------------------------------------------------------------------------


class SaleTermsResponse(BaseModel):
    """Authoritative on-chain AccessPayment.getSale(imageId) terms."""

    price_wei: str = Field(..., description="Exact uint256 access price in wei encoded as decimal string.")
    enabled: bool = Field(..., description="Whether on-chain purchases are currently enabled.")


class ImageMetadataResponse(BaseModel):
    """Image metadata combining DB catalog attributes with live on-chain/storage/cache state.

    Never contains plaintext bytes, AES keys, or absolute local server paths.
    """

    image_id: JsonIdentifier = Field(..., ge=1)
    title: str
    owner: str = Field(..., description="Authoritative on-chain owner address from ImageRegistry.")
    cid: str = Field(..., description="Authoritative on-chain IPFS CID of the encrypted object.")
    original_hash: str = Field(..., description="Authoritative on-chain 0x-prefixed SHA-256 of original bytes.")
    size_bytes: int = Field(..., gt=0)
    encrypted_size_bytes: int = Field(..., gt=0)
    mime_type: Literal["image/jpeg", "image/png", "image/webp"]
    status: Literal["Active", "Suspended"]
    registered_at: datetime
    sale: SaleTermsResponse
    has_access: bool | None = Field(
        default=None,
        description="Live on-chain AccessPayment.hasAccess for the authenticated wallet, or null if anonymous.",
    )
    in_ram_cache: bool
    in_ipfs: bool | None = Field(
        default=None,
        description="Live Kubo pin status, or null if IPFS node is currently unreachable.",
    )
    in_cold_storage: bool


class ImageListResponse(BaseModel):
    """Paginated image metadata catalog strictly scoped to the active deployment."""

    items: list[ImageMetadataResponse]
    total_returned: int = Field(..., ge=0)
    limit: int = Field(..., ge=1)
    offset: int = Field(..., ge=0)
    chain_id: int
    deployment_id: str
    owner_successful_downloads: JsonIdentifier | None = Field(
        default=None, ge=0, description="Successful deliveries of all images owned by the authenticated wallet, if requested."
    )


class PrepareUploadResponse(BaseModel):
    """Metadata returned by POST /api/images/prepare for signing ImageRegistry.registerImage in the wallet."""

    upload_id: str
    title: str
    mime_type: Literal["image/jpeg", "image/png", "image/webp"]
    size_bytes: int = Field(..., gt=0)
    encrypted_size_bytes: int = Field(..., gt=0)
    width: int = Field(..., gt=0)
    height: int = Field(..., gt=0)
    cid: str
    original_hash: str = Field(..., description="0x-prefixed 32-byte SHA-256 ready for registerImage(cid, originalHash).")
    chain_id: int
    deployment_id: str
    registry_address: str = Field(..., description="Checksummed ImageRegistry contract address.")
    status: Literal["pending"] = "pending"
    expires_at: datetime


class ConfirmUploadRequest(BaseModel):
    """Client payload to finalize a non-custodial upload after wallet tx ImageRegistry.registerImage."""

    model_config = ConfigDict(extra="forbid")

    upload_id: str = Field(..., min_length=8, max_length=128, description="upload_id returned by /api/images/prepare.")
    tx_hash: str = Field(..., min_length=66, max_length=66, description="0x-prefixed 32-byte Ethereum tx hash.")
    title: str | None = Field(default=None, min_length=1, max_length=200, description="Optional updated image title.")


class ConfirmUploadResponse(BaseModel):
    """Confirmed non-custodial upload response after independent on-chain verification and key promotion."""

    upload_id: str
    status: Literal["confirmed"] = "confirmed"
    idempotent: bool = False
    tx_hash: str
    image: ImageMetadataResponse


class VerifyIntegrityResponse(BaseModel):
    """Server-side reference AES-256-GCM + SHA-256 verification result (supplements browser Web Crypto)."""

    image_id: JsonIdentifier = Field(..., ge=1)
    cid: str
    source: Literal["ram_cache", "ipfs", "cold_storage"]
    expected_hash: str
    computed_hash: str
    aes_gcm_valid: bool
    sha256_matches: bool
    verified: bool
    checked_at: datetime


# ---------------------------------------------------------------------------
# LAB3-09C: ML & SHAP (OPT-4), Cache Telemetry/Planner/Simulation, Oracle & Audit
# ---------------------------------------------------------------------------


class ModelComparisonItem(BaseModel):
    """Actual evaluation & timing row loaded strictly from frozen ML scientific artifacts."""

    model_id: str
    algorithm: str
    config_id: str
    is_selected_production: bool
    val_select_mae: float
    val_select_rmse: float
    val_select_wape: float
    val_cal_mae: float
    val_cal_rmse: float
    val_cal_wape: float
    test_mae: float
    test_mae_ci95_low: float
    test_mae_ci95_high: float
    test_rmse: float
    test_rmse_ci95_low: float
    test_rmse_ci95_high: float
    test_wape: float
    test_wape_ci95_low: float
    test_wape_ci95_high: float
    test_mae_improvement_vs_baseline_pct: float
    test_picp_pct: float
    test_mpiw: float
    train_time_sec: float
    single_inference_mean_ms: float
    batch_1000_inference_mean_sec: float
    artifact_size_bytes: int | None = None
    model_sha256: str | None = None


class MlModelsResponse(BaseModel):
    """Full comparison of the 4 evaluated ML methods and active production model metadata."""

    selected_model_id: str
    selected_config_id: str
    selected_algorithm: str
    selected_model_sha256: str
    is_model_registered_onchain: bool | None = Field(
        default=None,
        description="Read-only CacheAuditRegistry.isModelRegistered(bytes32) status, or null if RPC unavailable.",
    )
    nominal_coverage: float
    selection_methodology: dict[str, Any]
    models: list[ModelComparisonItem]


class ShapContributionResponse(BaseModel):
    """Single feature SHAP attribution in raw prediction units (requests/day before clipping)."""

    feature: Literal["lag1", "lag2", "lag7", "mean7", "weekday"]
    value: float
    shap_value: float
    abs_shap_value: float


class ForecastResponse(BaseModel):
    """Persisted or freshly computed demand forecast with calibrated 80% interval and exact TreeSHAP."""

    forecast_id: JsonIdentifier | None = None
    persisted: bool = True
    image_id: JsonIdentifier | None = None
    mode: Literal["live_runtime", "synthetic_demo", "adhoc_validation"]
    feature_source: str
    dataset_image_id: int | None = None
    forecast_date: date | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    features: dict[str, int | float]
    raw_prediction: float
    predicted_count: float
    interval_low: float
    interval_high: float
    nominal_coverage: float
    stratum: str
    clipped_to_zero: bool
    model_version: str
    model_sha256: str
    base_value: float
    shap_contributions: list[ShapContributionResponse]
    shap_additivity_error: float
    should_cache: bool | None = None
    created_at: datetime | None = None


class ForecastListResponse(BaseModel):
    """Paginated list of persisted ml_forecasts strictly within the active deployment scope."""

    items: list[ForecastResponse]
    total_returned: int = Field(..., ge=0)
    limit: int = Field(..., ge=1)
    offset: int = Field(..., ge=0)
    chain_id: int
    deployment_id: str


class PredictRequest(BaseModel):
    """Operator request to run verified DemandForecaster for a registered image or ad-hoc 5-feature vector."""

    model_config = ConfigDict(extra="forbid")

    image_id: Uint256IdentifierInput | None = Field(default=None, description="On-chain image ID as a decimal string or a safe JSON integer.")
    mode: Literal["live_runtime", "synthetic_demo"] = "live_runtime"
    forecast_date: date | None = Field(
        default=None,
        description="UTC forecast date (YYYY-MM-DD). Defaults to today UTC for live_runtime.",
    )
    dataset_image_id: int | None = Field(
        default=None,
        ge=1,
        le=1000,
        description="Lab 1 dataset image_id (1..1000) for synthetic_demo mode.",
    )
    features: dict[str, Any] | None = Field(
        default=None,
        description="Optional explicit 5-feature dict {lag1, lag2, lag7, mean7, weekday} for ad-hoc validation/SHAP.",
    )


class RamCacheTelemetryResponse(BaseModel):
    """Live in-process RAMCache snapshot (operational telemetry, distinct from offline simulation)."""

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
    max_used_bytes: int
    max_total_bytes: int
    capacity_violations: int


class DeliverySourceBreakdown(BaseModel):
    requests: int
    bytes_served: int


class DailyUserDownloads(BaseModel):
    utc_date: date
    successful_downloads: int


class CacheAnalyticsResponse(BaseModel):
    """Operational RAMCache + PostgreSQL access_log telemetry for the active deployment scope."""

    chain_id: int
    deployment_id: str
    ram_cache: RamCacheTelemetryResponse
    total_user_requests: int
    successful_user_requests: int
    denied_user_requests: int
    error_user_requests: int
    user_served_bytes: int
    delivery_sources: dict[str, DeliverySourceBreakdown]
    prefetch_requests: int
    prefetch_bytes_served: int
    actual_prefetch_ratio: float
    latest_plan: dict[str, Any] | None = None
    daily_user_downloads: list[DailyUserDownloads] = Field(default_factory=list)
    cached_image_ids_lru: list[str] = Field(default_factory=list, description="Active scope: oldest to newest, ready entries only.")


class ExecuteCachePlanRequest(BaseModel):
    """Operator request to execute Cache Planner + sequential prefetching (or record LRU fallback)."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["live_runtime", "synthetic_demo"] = "live_runtime"
    forecast_date: date | None = Field(
        default=None,
        description="UTC forecast date (YYYY-MM-DD). Defaults to today UTC for live_runtime.",
    )
    explicit_prefetch_budget_bytes: int | None = Field(
        default=None,
        ge=0,
        description="Optional explicit byte budget cap (still capped by RAMCache capacity_bytes).",
    )
    require_full_history: bool = True


class CachePlanExecuteResponse(BaseModel):
    """Sanitized result of executing Cache Planner within active deployment scope."""

    plan_id: JsonIdentifier
    mode: Literal["live_runtime", "synthetic_demo"]
    forecast_date: date
    status: str
    model_sha256: str | None = None
    fallback_mode: bool
    fallback_reason: str | None = None
    capacity_bytes: int
    daily_budget_cap_bytes: int
    daily_budget_previously_consumed_bytes: int
    planned_prefetch_budget_bytes: int
    budget_source: str
    trailing_avg_daily_user_bytes: float
    actual_prefetch_bytes_transferred: int
    actual_prefetch_bytes_cached: int
    actual_prefetch_bytes_charged: int
    items: list[dict[str, Any]]


class CacheClearResponse(BaseModel):
    """Result of scope-isolated in-process RAMCache clear (preserves IPFS, Cold, keys, DB, and daily budget)."""

    cleared_entries: int
    ram_cache: RamCacheTelemetryResponse


class OraclePublishRequest(BaseModel):
    """Operator request to enqueue and optionally process a verified ML Oracle audit job."""

    model_config = ConfigDict(extra="forbid")

    image_id: Uint256IdentifierInput
    mode: Literal["live_runtime", "synthetic_demo"] = "live_runtime"
    forecast_date: date | None = None
    existing_forecast_id: BigintIdentifierInput | None = None
    should_cache: bool | None = None
    decision_source: Literal["cache_planner", "operator_demo"] | None = None
    dataset_image_id: int | None = Field(default=None, ge=1, le=1000)
    process_immediately: bool = Field(
        default=True,
        description="When true, executes OracleService.process_job(job_id) synchronously and returns exact resulting status.",
    )


class OracleJobResponse(BaseModel):
    """Sanitized Oracle job status row (never leaks signed_raw_tx_hex, local paths, or secrets)."""

    job_id: JsonIdentifier
    forecast_id: JsonIdentifier
    image_id: JsonIdentifier
    idempotency_key: str
    model_sha256: str
    input_data_hash: str
    report_hash: str | None = None
    report_uri: str | None = None
    status: Literal["pending", "prepared", "submitted", "confirmed", "failed_permanent", "blocked_paused"]
    attempts: int
    max_attempts: int
    tx_hash: str | None = None
    tx_nonce: JsonIdentifier | None = None
    audit_id: JsonIdentifier | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime


class OraclePublishResponse(BaseModel):
    """Honest Oracle publication outcome clearly distinguishing queued/submitted from on-chain confirmed."""

    job: OracleJobResponse
    job_created: bool
    reused_existing: bool
    onchain_confirmed: bool
    model_registered: bool | None = None
    detail: str


class OracleJobListResponse(BaseModel):
    """Paginated Oracle operations log strictly scoped to active deployment."""

    items: list[OracleJobResponse]
    total_returned: int = Field(..., ge=0)
    limit: int = Field(..., ge=1)
    offset: int = Field(..., ge=0)
    chain_id: int
    deployment_id: str


class OnchainAuditRecordResponse(BaseModel):
    """Authoritative 11-field AuditRecord read directly from CacheAuditRegistry.getAudit(auditId)."""

    audit_id: JsonIdentifier
    image_id: JsonIdentifier
    model_version: str
    model_version_hex: str
    is_model_registered: bool
    input_data_hash: str
    report_hash: str
    period_start: int
    period_end: int
    predicted_requests_scaled: int
    should_cache: bool
    oracle: str
    published_at: int
    report_uri: str


class AuditReportResponse(BaseModel):
    """On-chain AuditRecord paired with SHA-256-verified off-chain IPFS JSON report."""

    audit: OnchainAuditRecordResponse
    report: dict[str, Any]
    verified: bool
    computed_report_sha256: str


class VerifyAuditReportResponse(BaseModel):
    """Independent SHA-256 and field-level integrity verification of an on-chain audit report."""

    audit_id: JsonIdentifier
    verified: bool
    onchain_report_hash: str
    computed_report_hash: str
    input_data_hash: str
    model_version: str
    model_version_hex: str
    is_model_registered: bool
    report_uri: str
    checked_at: datetime


# ---------------------------------------------------------------------------
# LAB3-09D: Notifications (OPT-5)
# ---------------------------------------------------------------------------


class NotificationResponse(BaseModel):
    """One contract-event notification addressed to the authenticated wallet.

    uint256 values (image_id, audit_id and wei amounts inside payload.args) are decimal strings
    so JavaScript never loses IEEE-754 precision.
    """

    notification_id: JsonIdentifier
    event_name: str
    contract_name: Literal["ImageRegistry", "AccessPayment", "CacheAuditRegistry"]
    contract_address: str = Field(..., description="Checksummed source contract address.")
    image_id: str | None = None
    audit_id: str | None = None
    tx_hash: str
    block_number: int
    log_index: int
    payload: dict[str, Any] = Field(..., description="Decoded ABI event arguments as JSON-safe strings.")
    is_read: bool
    created_at: datetime


class NotificationListResponse(BaseModel):
    """Paginated notifications of the authenticated wallet inside the active deployment scope."""

    items: list[NotificationResponse]
    total_returned: int = Field(..., ge=0)
    unread_count: int = Field(..., ge=0, description="Unread notifications of this wallet (not only this page).")
    limit: int = Field(..., ge=1)
    offset: int = Field(..., ge=0)
    chain_id: int
    deployment_id: str


class MarkAllNotificationsReadResponse(BaseModel):
    marked_read: int = Field(..., ge=0)
    unread_count: int = Field(..., ge=0)
