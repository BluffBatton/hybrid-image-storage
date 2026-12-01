"""FastAPI application factory, lifespan lifecycle, dependencies, and LAB3-09A through LAB3-09D routes.

Scope (LAB3-09A through LAB3-09D):
- Centralized config validation & single-process resource lifecycle (lifespan)
- GET /api/health
- GET /api/auth/nonce, POST /api/auth/verify, GET /api/auth/me
- GET /api/images, GET /api/images/{image_id}
- POST /api/images/prepare, POST /api/images/confirm
- GET /api/images/{image_id}/content, POST /api/images/{image_id}/verify-integrity
- GET /api/ml/models, GET /api/ml/predictions, GET /api/ml/predictions/{image_id}, POST /api/ml/predict
- GET /api/cache/analytics, GET /api/cache/simulation, POST /api/cache/plan/execute, DELETE /api/cache/clear
- POST /api/oracle/publish, GET /api/oracle/jobs, GET /api/audit/reports/{audit_id}, POST /api/audit/reports/{audit_id}/verify
- GET /api/notifications, POST /api/notifications/{notification_id}/read, POST /api/notifications/read-all
- OpenAPI (/docs and /openapi.json) with HTTPBearer security scheme
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import anyio
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.api.auth import (
    AuthError,
    AuthenticatedPrincipal,
    issue_auth_nonce,
    resolve_wallet_roles,
    verify_session_token,
    verify_wallet_signature_and_issue_session,
)
from backend.api.cache_routes import build_cache_router
from backend.api.config import ApiConfig
from backend.api.event_indexer import EventIndexer, run_indexer_loop
from backend.api.health import evaluate_system_health
from backend.api.images import ImageApiError, UploadBodyLimitMiddleware, build_images_router
from backend.api.ml_routes import build_ml_router
from backend.api.notifications_routes import build_notifications_router
from backend.api.oracle_audit_routes import build_oracle_audit_router
from backend.api.schemas import (
    AuthMeResponse,
    ErrorResponse,
    HealthResponse,
    NonceResponse,
    VerifyAuthRequest,
    VerifyAuthResponse,
)
from backend.blockchain_client import (
    DeploymentContext,
    LOCAL_CHAIN_ID,
    get_active_oracle,
    load_deployment,
)
from backend.cache.ram_cache import RAMCache
from backend.db.connection import check_database_health, init_schema
from backend.ipfs_client import ipfs_add_and_pin, ipfs_cat, ipfs_is_pinned, ipfs_version
from ml.inference import DemandForecaster
from oracle.preparation import load_verified_oracle_forecaster
from oracle.service import OracleService, resolve_oracle_private_key

LOGGER = logging.getLogger("hybrid_storage.api")

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BearerAuth",
    description="HS256 Bearer session token returned by POST /api/auth/verify.",
)


@dataclass(frozen=True)
class DeploymentScope:
    """Validated active blockchain deployment scope injected into route handlers."""

    network: str
    chain_id: int
    deployment_id: str
    image_registry_address: str
    access_payment_address: str
    audit_registry_address: str


@dataclass
class AppState:
    """Process-scoped live resources managed strictly by FastAPI lifespan."""

    config: ApiConfig
    scope: DeploymentScope
    ram_cache: RAMCache
    started_at: datetime
    forecaster: DemandForecaster | None = None
    deployment_ctx: DeploymentContext | None = None
    oracle_service: OracleService | None = None
    db_initialized: bool = False
    db_health_fn: Callable[[str], dict[str, Any]] = check_database_health
    event_indexer: EventIndexer | None = None
    ipfs_version_fn: Callable[..., str] = ipfs_version
    ipfs_add_fn: Callable[..., str] = ipfs_add_and_pin
    ipfs_cat_fn: Callable[..., bytes] = ipfs_cat
    ipfs_is_pinned_fn: Callable[..., bool] = ipfs_is_pinned
    load_deployment_fn: Callable[..., DeploymentContext] = load_deployment


def _initialize_resources_sync(
    config: ApiConfig,
    *,
    forecaster_override: DemandForecaster | None = None,
    deployment_ctx_override: DeploymentContext | None = None,
    oracle_service_override: OracleService | None = None,
    db_health_fn: Callable[[str], dict[str, Any]] = check_database_health,
    ipfs_version_fn: Callable[..., str] = ipfs_version,
    ipfs_add_fn: Callable[..., str] = ipfs_add_and_pin,
    ipfs_cat_fn: Callable[..., bytes] = ipfs_cat,
    ipfs_is_pinned_fn: Callable[..., bool] = ipfs_is_pinned,
    load_deployment_fn: Callable[..., DeploymentContext] = load_deployment,
    skip_schema_init: bool = False,
) -> AppState:
    """Blocking startup helper executed inside AnyIO worker thread (never inside asyncio loop)."""
    scope = DeploymentScope(
        network=config.network,
        chain_id=config.expected_chain_id,
        deployment_id=config.deployment_id,
        image_registry_address=config.expected_image_registry,
        access_payment_address=config.expected_access_payment,
        audit_registry_address=config.expected_audit_registry,
    )
    ram_cache = RAMCache(capacity_bytes=config.cache_capacity_bytes)
    started_at = datetime.now(timezone.utc)

    db_initialized = False
    if not skip_schema_init:
        try:
            init_schema(config.database_url)
            db_initialized = True
        except Exception as exc:
            LOGGER.warning("PostgreSQL schema initialization deferred (degraded startup): %s", type(exc).__name__)
            if not config.allow_degraded_startup:
                raise

    forecaster = forecaster_override
    if forecaster is None:
        try:
            forecaster = load_verified_oracle_forecaster(
                artifacts_dir=config.artifacts_dir,
                trusted_manifest_path=config.trusted_manifest_path,
            )
        except Exception as exc:
            LOGGER.warning("Verified ML model unavailable at startup (LRU fallback active): %s", type(exc).__name__)
            if not config.allow_degraded_startup:
                raise

    deployment_ctx = deployment_ctx_override
    if deployment_ctx is None:
        try:
            ctx = load_deployment_fn(
                config.deployment_manifest_path,
                config.repo_root,
                rpc_url=config.ethereum_rpc_url,
                timeout=3.0,
                load_env_signers=False,
            )
            if (
                int(ctx.chain_id) != config.expected_chain_id
                or ctx.image_registry.address.lower() != config.expected_image_registry
                or ctx.access_payment.address.lower() != config.expected_access_payment
                or ctx.cache_audit_registry.address.lower() != config.expected_audit_registry
            ):
                raise RuntimeError("Connected blockchain deployment does not match configured deployment scope")
            deployment_ctx = ctx
        except Exception as exc:
            LOGGER.warning("Ethereum deployment unavailable at startup: %s", type(exc).__name__)
            if not config.allow_degraded_startup:
                raise

    oracle_service = oracle_service_override
    if (
        oracle_service is None
        and deployment_ctx is not None
        and forecaster is not None
        and config.expected_chain_id == LOCAL_CHAIN_ID
    ):
        try:
            oracle_addr = get_active_oracle(deployment_ctx)
            oracle_pk = resolve_oracle_private_key(
                expected_oracle_address=oracle_addr,
                chain_id=deployment_ctx.chain_id,
            )
            oracle_service = OracleService(
                database_url=config.database_url,
                deployment_ctx=deployment_ctx,
                deployment_id=config.deployment_id,
                oracle_address=oracle_addr,
                oracle_private_key=oracle_pk,
                forecaster=forecaster,
                oracle_artifacts_dir=config.oracle_artifacts_dir,
                ipfs_api_url=config.ipfs_api_url,
            )
        except Exception as exc:
            LOGGER.info("OracleService active signer not initialized at startup (%s)", type(exc).__name__)

    return AppState(
        config=config,
        scope=scope,
        ram_cache=ram_cache,
        started_at=started_at,
        forecaster=forecaster,
        deployment_ctx=deployment_ctx,
        oracle_service=oracle_service,
        db_initialized=db_initialized,
        db_health_fn=db_health_fn,
        ipfs_version_fn=ipfs_version_fn,
        ipfs_add_fn=ipfs_add_fn,
        ipfs_cat_fn=ipfs_cat_fn,
        ipfs_is_pinned_fn=ipfs_is_pinned_fn,
        load_deployment_fn=load_deployment_fn,
    )


def get_app_state(request: Request) -> AppState:
    state: AppState | None = getattr(request.app.state, "hybrid", None)
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Application resources are not initialized",
        )
    return state


def get_deployment_scope(state: AppState = Depends(get_app_state)) -> DeploymentScope:
    return state.scope


def get_current_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    state: AppState = Depends(get_app_state),
) -> AuthenticatedPrincipal:
    """Validate Bearer JWT and resolve live server/on-chain roles on EVERY protected request."""
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise AuthError("Missing or invalid Authorization Bearer header", code="missing_token", status_code=401)

    claims = verify_session_token(credentials.credentials, config=state.config)
    roles, is_operator, has_owned = resolve_wallet_roles(
        wallet_address=claims.wallet_address,
        config=state.config,
        deployment_ctx=state.deployment_ctx,
    )
    return AuthenticatedPrincipal(
        session=claims,
        roles=roles,
        is_operator=is_operator,
        has_owned_images=has_owned,
    )


def get_optional_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    state: AppState = Depends(get_app_state),
) -> AuthenticatedPrincipal | None:
    """Resolve authenticated wallet if Authorization header is present; return None if absent.

    If an Authorization header IS provided, it must be a valid Bearer JWT (never silently ignored).
    """
    if "authorization" not in request.headers:
        return None
    return get_current_principal(credentials=credentials, state=state)


def require_operator(
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    """Fail-closed Operator guard for administrative endpoints (reused in LAB3-09C)."""
    if not principal.is_operator:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Operator privileges are required for this action",
        )
    return principal


def create_app(
    config: ApiConfig | None = None,
    *,
    forecaster: DemandForecaster | None = None,
    deployment_ctx: DeploymentContext | None = None,
    oracle_service: OracleService | None = None,
    db_health_fn: Callable[[str], dict[str, Any]] = check_database_health,
    ipfs_version_fn: Callable[..., str] = ipfs_version,
    ipfs_add_fn: Callable[..., str] = ipfs_add_and_pin,
    ipfs_cat_fn: Callable[..., bytes] = ipfs_cat,
    ipfs_is_pinned_fn: Callable[..., bool] = ipfs_is_pinned,
    load_deployment_fn: Callable[..., DeploymentContext] = load_deployment,
    skip_schema_init: bool = False,
    enable_event_indexer: bool = True,
) -> FastAPI:
    """Create and configure the Hybrid Storage FastAPI application (LAB3-09A..D)."""
    resolved_config = config if config is not None else ApiConfig.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app_state = await anyio.to_thread.run_sync(
            lambda: _initialize_resources_sync(
                resolved_config,
                forecaster_override=forecaster,
                deployment_ctx_override=deployment_ctx,
                oracle_service_override=oracle_service,
                db_health_fn=db_health_fn,
                ipfs_version_fn=ipfs_version_fn,
                ipfs_add_fn=ipfs_add_fn,
                ipfs_cat_fn=ipfs_cat_fn,
                ipfs_is_pinned_fn=ipfs_is_pinned_fn,
                load_deployment_fn=load_deployment_fn,
                skip_schema_init=skip_schema_init,
            )
        )
        app.state.hybrid = app_state
        indexer_task: asyncio.Task[None] | None = None
        indexer_stop = asyncio.Event()
        if (
            enable_event_indexer
            and resolved_config.event_indexer_enabled
            and app_state.deployment_ctx is not None
        ):
            try:
                app_state.event_indexer = EventIndexer(
                    config=resolved_config,
                    scope=app_state.scope,
                    deployment_ctx=app_state.deployment_ctx,
                )
                indexer_task = asyncio.create_task(
                    run_indexer_loop(
                        app_state.event_indexer,
                        resolved_config.indexer_poll_interval_seconds,
                        indexer_stop,
                    )
                )
            except Exception as exc:
                LOGGER.warning("Event indexer not started: %s", type(exc).__name__)
        try:
            yield
        finally:
            indexer_stop.set()
            if indexer_task is not None:
                await indexer_task
            app_state.ram_cache.clear()

    app = FastAPI(
        title="Hybrid Storage API",
        version="0.3.0",
        description=(
            "HTTP API layer for Hybrid Image Storage with Demand Forecasting (Lab 3). "
            "Provides live subsystem health diagnostics, EIP-191 wallet authentication, "
            "non-custodial image upload (prepare/confirm), fail-closed content delivery, "
            "ML demand forecasting with TreeSHAP (OPT-4), RAMCache analytics/planning/simulation, "
            "and verified Oracle/Audit operations."
        ),
        lifespan=lifespan,
        openapi_tags=[
            {"name": "System", "description": "Live read-only subsystem health and service telemetry."},
            {"name": "Auth", "description": "Non-custodial EIP-191 wallet sign-in and Bearer session profile."},
            {"name": "Images", "description": "Catalog metadata, non-custodial upload, fail-closed download, and integrity."},
            {"name": "ML", "description": "Model comparison, persisted demand forecasts, 80% intervals, and TreeSHAP (OPT-4)."},
            {"name": "Cache", "description": "Operational RAMCache telemetry, 5-strategy simulation, planner execution, and clear."},
            {"name": "Oracle & Audit", "description": "Verified ML Oracle publication, jobs log, and on-chain audit report verification."},
            {"name": "Notifications", "description": "OPT-5 contract-event notifications of the authenticated wallet."},
        ],
    )

    @app.middleware("http")
    async def handle_unexpected_error(request: Request, call_next: Callable) -> Any:
        try:
            return await call_next(request)
        except Exception as exc:
            LOGGER.error("Unhandled API error (%s)", type(exc).__name__)
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content=ErrorResponse(detail="Internal server error", code="internal_error").model_dump(),
            )

    app.add_middleware(UploadBodyLimitMiddleware, protected_path="/api/images/prepare")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(resolved_config.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["X-Storage-Source", "X-Original-SHA256"],
    )

    # --- Uniform sanitized error handlers (zero secrets, zero local paths, zero stack traces) ---

    @app.exception_handler(ImageApiError)
    async def handle_image_api_error(_request: Request, exc: ImageApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorResponse(detail=exc.detail, code=exc.code).model_dump(),
        )

    @app.exception_handler(AuthError)
    async def handle_auth_error(_request: Request, exc: AuthError) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorResponse(detail=exc.detail, code=exc.code).model_dump(),
            headers=headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        safe_detail = exc.detail if isinstance(exc.detail, str) else "Request error"
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorResponse(detail=safe_detail, code=f"http_{exc.status_code}").model_dump(),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        first_msg = "Request validation failed"
        errors = exc.errors()
        if errors:
            loc = ".".join(str(part) for part in errors[0].get("loc", ()))
            msg = str(errors[0].get("msg", "invalid value"))
            first_msg = f"{loc}: {msg}" if loc else msg
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=ErrorResponse(detail=first_msg, code="validation_error").model_dump(),
        )

    # --- Routes (synchronous def -> executed in AnyIO threadpool, never blocking asyncio loop) ---

    @app.get(
        "/api/health",
        tags=["System"],
        summary="Live subsystem health check",
        response_model=HealthResponse,
        responses={
            200: {"model": HealthResponse, "description": "API is reachable (healthy or degraded auxiliary subsystem)."},
            503: {"model": HealthResponse, "description": "Critical PostgreSQL storage backend is unavailable."},
        },
    )
    def api_health(state: AppState = Depends(get_app_state)) -> JSONResponse:
        report, http_code = evaluate_system_health(
            config=state.config,
            ram_cache=state.ram_cache,
            started_at=state.started_at,
            forecaster=state.forecaster,
            deployment_ctx=state.deployment_ctx,
            oracle_service=state.oracle_service,
            db_health_fn=state.db_health_fn,
            ipfs_version_fn=state.ipfs_version_fn,
            load_deployment_fn=state.load_deployment_fn,
        )
        return JSONResponse(status_code=http_code, content=report.model_dump(mode="json"))

    @app.get(
        "/api/auth/nonce",
        tags=["Auth"],
        summary="Issue single-use EIP-191 sign-in nonce",
        response_model=NonceResponse,
        responses={
            400: {"model": ErrorResponse, "description": "Invalid Ethereum wallet address."},
            422: {"model": ErrorResponse, "description": "Missing or malformed query parameter."},
            503: {"model": ErrorResponse, "description": "Database unavailable to persist auth nonce."},
        },
    )
    def api_auth_nonce(
        address: str = Query(..., min_length=42, max_length=42, description="0x-prefixed Ethereum wallet address."),
        state: AppState = Depends(get_app_state),
    ) -> NonceResponse:
        try:
            issued = issue_auth_nonce(wallet_address=address, config=state.config)
        except AuthError:
            raise
        except Exception as exc:
            LOGGER.warning("Failed to persist auth nonce: %s", type(exc).__name__)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication storage temporarily unavailable",
            ) from exc
        return NonceResponse(**issued)

    @app.post(
        "/api/auth/verify",
        tags=["Auth"],
        summary="Verify EIP-191 signature and issue Bearer session token",
        response_model=VerifyAuthResponse,
        responses={
            400: {"model": ErrorResponse, "description": "Malformed wallet address, nonce, or signature."},
            401: {"model": ErrorResponse, "description": "Invalid signature, signer mismatch, expired, or reused nonce."},
            422: {"model": ErrorResponse, "description": "Invalid request payload schema."},
        },
    )
    def api_auth_verify(
        payload: VerifyAuthRequest,
        state: AppState = Depends(get_app_state),
    ) -> VerifyAuthResponse:
        result = verify_wallet_signature_and_issue_session(
            wallet_address=payload.address,
            signature=payload.signature,
            nonce=payload.nonce,
            config=state.config,
            deployment_ctx=state.deployment_ctx,
        )
        return VerifyAuthResponse(**result)

    @app.get(
        "/api/auth/me",
        tags=["Auth"],
        summary="Return authenticated wallet profile and freshly resolved roles",
        response_model=AuthMeResponse,
        responses={
            401: {"model": ErrorResponse, "description": "Missing, tampered, expired, or wrong-scope Bearer token."},
        },
    )
    def api_auth_me(
        principal: AuthenticatedPrincipal = Depends(get_current_principal),
    ) -> AuthMeResponse:
        return AuthMeResponse(
            address=principal.session.checksum_address,
            chain_id=principal.session.chain_id,
            deployment_id=principal.session.deployment_id,
            roles=list(principal.roles),
            is_operator=principal.is_operator,
            has_owned_images=principal.has_owned_images,
            session_expires_at=principal.session.expires_at,
        )

    app.include_router(
        build_images_router(
            get_app_state_dep=get_app_state,
            get_current_principal_dep=get_current_principal,
            get_optional_principal_dep=get_optional_principal,
        )
    )
    app.include_router(
        build_ml_router(
            get_app_state_dep=get_app_state,
            require_operator_dep=require_operator,
        )
    )
    app.include_router(
        build_cache_router(
            get_app_state_dep=get_app_state,
            require_operator_dep=require_operator,
        )
    )
    app.include_router(
        build_oracle_audit_router(
            get_app_state_dep=get_app_state,
            require_operator_dep=require_operator,
        )
    )
    app.include_router(
        build_notifications_router(
            get_app_state_dep=get_app_state,
            get_current_principal_dep=get_current_principal,
        )
    )

    return app
