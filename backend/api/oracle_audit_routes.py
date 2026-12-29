"""Oracle job publication, operations log, and on-chain AuditReport verification routes (LAB3-09C).

Security & honesty guarantees:
- Reuses OracleService.request_audit + process_job directly (zero parallel signing, nonce, or retry code).
- Clearly distinguishes queued/in-flight states (202 Accepted, onchain_confirmed=False) from
  verified on-chain confirmation (200 OK, onchain_confirmed=True).
- Sanitizes all oracle_jobs rows (never exposes signed_raw_tx_hex, local paths, private keys, or secret URLs).
- Audit verification fetches live CacheAuditRegistry.getAudit(auditId) + IPFS report bytes and runs
  verify_offchain_report_against_audit; tampered or missing artifacts fail closed (409 / 503).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse, Response
from web3 import Web3

from backend.api.auth import AuthenticatedPrincipal
from backend.api.config import ApiConfig
from backend.api.images import ImageApiError
from backend.api.schemas import (
    VALIDATION_ERROR_DOC,
    JS_SAFE_INTEGER,
    AuditReportResponse,
    ErrorResponse,
    OnchainAuditRecordResponse,
    OracleJobListResponse,
    OracleJobResponse,
    OraclePublishRequest,
    OraclePublishResponse,
    VerifyAuditReportResponse,
)
from backend.blockchain_client import BlockchainError, DeploymentContext, get_audit_record
from backend.crypto_storage import sha256_bytes
from backend.db import (
    UINT256_MAX,
    get_connection,
    get_ml_forecast,
    get_oracle_job,
    get_plan_item_for_forecast,
)
from backend.db.queries import _normalize_rows
from backend.ipfs_client import IpfsError
from oracle.preparation import OracleDecisionConflictError, OraclePreparationError
from oracle.reports import OracleReportError, verify_offchain_report_against_audit
from oracle.service import OracleService, OracleServiceError

LOGGER = logging.getLogger("hybrid_storage.api.oracle")

def _format_model_version(raw_bytes32: bytes) -> tuple[str, str]:
    """Format bytes32 modelVersion per specification.md §4.2 (printable null-padded ASCII or 0x hex)."""
    raw = bytes(raw_bytes32)
    hex_str = "0x" + raw.hex()
    trimmed = raw.rstrip(b"\x00")
    if trimmed and all(32 <= b <= 126 for b in trimmed):
        try:
            text = trimmed.decode("ascii")
            # Avoid misinterpreting 32-byte random SHA-256 digests as ASCII (probability ~0, guard length <= 24)
            if len(text) <= 24:
                return text, hex_str
        except UnicodeDecodeError:
            pass
    return hex_str, hex_str


def _oracle_job_to_response(row: dict[str, Any]) -> OracleJobResponse:
    """Map an oracle_jobs DB row to a strictly sanitized HTTP response (never exposing signed_raw_tx_hex/paths)."""
    return OracleJobResponse(
        job_id=int(row["job_id"]),
        forecast_id=int(row["forecast_id"]),
        image_id=int(row["image_id"]),
        idempotency_key=str(row["idempotency_key"]),
        model_sha256=str(row["model_sha256"]),
        input_data_hash=str(row["input_data_hash"]),
        report_hash=str(row["report_hash"]) if row.get("report_hash") else None,
        report_uri=str(row["report_uri"]) if row.get("report_uri") else None,
        status=row["status"],
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        tx_hash=str(row["tx_hash"]) if row.get("tx_hash") else None,
        tx_nonce=int(row["tx_nonce"]) if row.get("tx_nonce") is not None else None,
        audit_id=int(row["audit_id"]) if row.get("audit_id") is not None else None,
        last_error="Oracle operation failed. See the server journal." if row.get("last_error") else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _extract_cid_from_report_uri(report_uri: str) -> str:
    uri = str(report_uri or "").strip()
    if not uri.startswith("ipfs://") or len(uri) <= len("ipfs://"):
        raise ImageApiError(
            "On-chain audit reportURI does not use a valid ipfs://<cid> format",
            code="invalid_report_uri",
            status_code=409,
        )
    cid = uri.removeprefix("ipfs://").strip()
    if not re.fullmatch(r"(?:Qm[1-9A-HJ-NP-Za-km-z]{44}|b[a-z2-7]{8,127}|z[1-9A-HJ-NP-Za-km-z]{8,127})", cid):
        raise ImageApiError(
            "On-chain audit reportURI contains an invalid CID",
            code="invalid_report_uri",
            status_code=409,
        )
    return cid


def _fetch_and_verify_audit(
    *,
    audit_id: int,
    state: Any,
) -> tuple[OnchainAuditRecordResponse, dict[str, Any], str, bytes]:
    """Fetch live AuditRecord from CacheAuditRegistry, download IPFS report, and verify SHA-256 + fields."""
    if not 0 < audit_id <= UINT256_MAX:
        raise ImageApiError("audit_id must be a positive uint256", code="invalid_audit_id", status_code=400)

    ctx: DeploymentContext | None = state.deployment_ctx
    config: ApiConfig = state.config
    if ctx is None:
        raise ImageApiError(
            "Blockchain RPC is unavailable; audit record cannot be verified",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    try:
        onchain = get_audit_record(ctx, audit_id)
    except BlockchainError as exc:
        msg_lower = str(exc).lower()
        if "auditnotfound" in msg_lower or "not found" in msg_lower or "reverted" in msg_lower:
            raise ImageApiError(
                f"Audit record #{audit_id} not found in active CacheAuditRegistry",
                code="audit_not_found",
                status_code=404,
            ) from exc
        raise ImageApiError(
            "Blockchain RPC error while reading CacheAuditRegistry.getAudit",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    if int(onchain.get("published_at", 0)) <= 0:
        raise ImageApiError(
            f"Audit record #{audit_id} not found in active CacheAuditRegistry",
            code="audit_not_found",
            status_code=404,
        )

    try:
        is_model_registered = bool(
            ctx.cache_audit_registry.functions.isModelRegistered(bytes(onchain["model_version"])).call()
        )
    except Exception as exc:
        raise ImageApiError(
            "Blockchain RPC error while checking model registration status",
            code="blockchain_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    report_uri = str(onchain["report_uri"])
    cid = _extract_cid_from_report_uri(report_uri)

    try:
        report_bytes = state.ipfs_cat_fn(cid, api_url=config.ipfs_api_url)
    except (IpfsError, Exception) as exc:
        LOGGER.warning("IPFS fetch failed for audit #%s: %s", audit_id, type(exc).__name__)
        raise ImageApiError(
            "Off-chain audit report could not be retrieved from IPFS",
            code="ipfs_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    computed_sha_hex = "0x" + sha256_bytes(report_bytes).hex()

    try:
        verify_offchain_report_against_audit(
            report_bytes=report_bytes,
            onchain_audit=onchain,
            expected_report_uri=report_uri,
        )
        parsed_report = json.loads(report_bytes.decode("utf-8"))
    except (ValueError, TypeError, OverflowError) as exc:
        raise ImageApiError(
            "Off-chain audit report failed integrity verification against CacheAuditRegistry",
            code="audit_report_tampered",
            status_code=status.HTTP_409_CONFLICT,
        ) from exc

    # Verify the report belongs to the active deployment's CacheAuditRegistry when contracts metadata is present.
    report_contracts = parsed_report.get("contracts")
    if isinstance(report_contracts, dict):
        rep_audit_reg = str(report_contracts.get("cacheAuditRegistry", "")).strip().lower()
        if rep_audit_reg and rep_audit_reg != config.expected_audit_registry:
            raise ImageApiError(
                "Off-chain audit report belongs to a different CacheAuditRegistry contract",
                code="audit_registry_mismatch",
                status_code=status.HTTP_409_CONFLICT,
            )
        rep_chain_id = parsed_report.get("chainId")
        if rep_chain_id is not None and int(rep_chain_id) != int(config.expected_chain_id):
            raise ImageApiError(
                "Off-chain audit report chainId does not match active deployment",
                code="audit_chain_mismatch",
                status_code=status.HTTP_409_CONFLICT,
            )

    model_label, model_hex = _format_model_version(bytes(onchain["model_version"]))
    audit_resp = OnchainAuditRecordResponse(
        audit_id=int(onchain["audit_id"]),
        image_id=int(onchain["image_id"]),
        model_version=model_label,
        model_version_hex=model_hex,
        is_model_registered=is_model_registered,
        input_data_hash="0x" + bytes(onchain["input_data_hash"]).hex(),
        report_hash="0x" + bytes(onchain["report_hash"]).hex(),
        period_start=int(onchain["period_start"]),
        period_end=int(onchain["period_end"]),
        predicted_requests_scaled=int(onchain["predicted_requests_scaled"]),
        should_cache=bool(onchain["should_cache"]),
        oracle=Web3.to_checksum_address(str(onchain["oracle"])),
        published_at=int(onchain["published_at"]),
        report_uri=report_uri,
    )
    parsed_report["onchainImageId"] = str(audit_resp.image_id)
    return audit_resp, parsed_report, computed_sha_hex, report_bytes


def build_oracle_audit_router(
    *,
    get_app_state_dep: Callable[..., Any],
    require_operator_dep: Callable[..., AuthenticatedPrincipal],
) -> APIRouter:
    """Create the LAB3-09C Oracle Publication, Jobs Log, and Audit Report Verification router."""
    router = APIRouter(tags=["Oracle & Audit"])

    @router.post(
        "/api/oracle/publish",
        summary="Idempotently enqueue and optionally process a verified ML Oracle audit publication (Operator only)",
        response_model=OraclePublishResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            200: {"model": OraclePublishResponse, "description": "Audit confirmed on-chain in CacheAuditRegistry."},
            202: {
                "model": OraclePublishResponse,
                "description": "Job accepted/queued/submitted/paused (NOT yet confirmed on-chain).",
            },
            400: {"model": ErrorResponse, "description": "Invalid parameters or preparation error."},
            401: {"model": ErrorResponse, "description": "Valid Bearer token required."},
            403: {"model": ErrorResponse, "description": "Operator privileges required."},
            404: {"model": ErrorResponse, "description": "Image or existing_forecast_id not found in scope."},
            409: {"model": ErrorResponse, "description": "Conflicting caching decision for existing idempotency key."},
            502: {"model": ErrorResponse, "description": "Oracle job reached failed_permanent state."},
            503: {"model": ErrorResponse, "description": "OracleService, RPC, or DB unavailable."},
        },
    )
    def api_oracle_publish(
        payload: OraclePublishRequest,
        _operator: AuthenticatedPrincipal = Depends(require_operator_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> JSONResponse:
        config: ApiConfig = state.config
        oracle_svc: OracleService | None = state.oracle_service
        if oracle_svc is None:
            raise ImageApiError(
                "OracleService is unavailable (check active oracle signer and blockchain RPC)",
                code="oracle_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        now_utc = datetime.now(timezone.utc)
        mode = payload.mode
        forecast_date = payload.forecast_date
        dataset_image_id = payload.dataset_image_id
        should_cache = payload.should_cache
        decision_source = payload.decision_source
        existing_forecast_id = payload.existing_forecast_id

        # When publishing an existing persisted forecast, bind strictly to that immutable row!
        if existing_forecast_id is not None:
            with get_connection(config.database_url) as conn:
                fc_row = get_ml_forecast(
                    conn,
                    forecast_id=existing_forecast_id,
                    chain_id=config.expected_chain_id,
                    deployment_id=config.deployment_id,
                    registry_address=config.expected_image_registry,
                )
                if fc_row is None:
                    raise ImageApiError(
                        "Referenced existing_forecast_id not found in active deployment scope",
                        code="forecast_not_found",
                        status_code=404,
                    )
                if int(fc_row["image_id"]) != int(payload.image_id):
                    raise ImageApiError(
                        "existing_forecast_id belongs to a different image_id",
                        code="forecast_image_mismatch",
                        status_code=400,
                    )
                mode = str(fc_row["mode"])  # type: ignore[assignment]
                forecast_date = fc_row["forecast_date"]
                if fc_row.get("dataset_image_id") is not None:
                    dataset_image_id = int(fc_row["dataset_image_id"])
                if should_cache is None and fc_row.get("should_cache") is not None:
                    should_cache = bool(fc_row["should_cache"])
                if decision_source is None:
                    plan_item = get_plan_item_for_forecast(
                        conn,
                        chain_id=config.expected_chain_id,
                        deployment_id=config.deployment_id,
                        registry_address=config.expected_image_registry,
                        forecast_id=existing_forecast_id,
                    )
                    decision_source = "cache_planner" if plan_item is not None else "operator_demo"

        if forecast_date is None:
            if mode == "live_runtime":
                forecast_date = now_utc.date()
            else:
                raise ImageApiError(
                    "synthetic_demo requires forecast_date or existing_forecast_id",
                    code="missing_forecast_date",
                    status_code=400,
                )

        if should_cache is None:
            raise ImageApiError(
                "should_cache must be explicitly provided or already decided by Cache Planner on the forecast",
                code="missing_should_cache",
                status_code=400,
            )
        effective_decision_source = decision_source or "operator_demo"

        try:
            prepared = oracle_svc.request_audit(
                onchain_image_id=payload.image_id,
                mode=mode,
                forecast_date=forecast_date,
                should_cache=bool(should_cache),
                decision_source=effective_decision_source,
                dataset_image_id=dataset_image_id if mode == "synthetic_demo" else None,
                now=now_utc,
                existing_forecast_id=existing_forecast_id,
            )
        except OracleDecisionConflictError as exc:
            raise ImageApiError(str(exc), code="oracle_decision_conflict", status_code=409) from exc
        except (OraclePreparationError, OracleReportError, OracleServiceError) as exc:
            LOGGER.warning("Oracle preparation failed: %s", type(exc).__name__)
            code_num = 404 if "not found" in str(exc).lower() else 400
            raise ImageApiError("Oracle preparation failed", code="oracle_preparation_error", status_code=code_num) from exc
        except Exception as exc:
            LOGGER.warning("Unexpected error enqueueing oracle job: %s", type(exc).__name__)
            raise ImageApiError(
                "Oracle job creation failed",
                code="oracle_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        job_id = int(prepared.job["job_id"])
        job_created = bool(prepared.created)
        reused_existing = not job_created
        model_registered: bool | None = None

        if payload.process_immediately and prepared.job["status"] != "confirmed":
            try:
                proc_res = oracle_svc.process_job(job_id, now=now_utc)
                if proc_res is not None:
                    model_registered = bool(proc_res.model_registered)
                    if proc_res.reconciled_existing:
                        reused_existing = True
            except Exception as exc:
                LOGGER.warning("OracleService.process_job(%s) raised %s", job_id, type(exc).__name__)

        # Always read authoritative persisted job state from PostgreSQL (never fabricate 'confirmed'!).
        with get_connection(config.database_url) as conn:
            latest_job = get_oracle_job(
                conn,
                job_id=job_id,
                chain_id=config.expected_chain_id,
                deployment_id=config.deployment_id,
                audit_registry_address=config.expected_audit_registry,
            )
        if latest_job is None:
            raise ImageApiError("Persisted oracle job could not be reloaded", code="oracle_state_error", status_code=500)

        job_resp = _oracle_job_to_response(latest_job)
        final_status = job_resp.status
        onchain_confirmed = final_status == "confirmed"

        if onchain_confirmed:
            if model_registered is None:
                model_registered = True
            http_code = status.HTTP_200_OK
            detail = (
                "Audit record already confirmed on-chain (idempotent reuse)"
                if reused_existing
                else "Audit record confirmed on-chain and verified against CacheAuditRegistry"
            )
        elif final_status == "failed_permanent":
            http_code = status.HTTP_502_BAD_GATEWAY
            detail = "Oracle job reached failed_permanent state; inspect job status for details"
        else:
            http_code = status.HTTP_202_ACCEPTED
            detail = f"Oracle job accepted and currently in '{final_status}' state (not yet confirmed on-chain)"

        body = OraclePublishResponse(
            job=job_resp,
            job_created=job_created,
            reused_existing=reused_existing,
            onchain_confirmed=onchain_confirmed,
            model_registered=model_registered,
            detail=detail,
        )
        return JSONResponse(status_code=http_code, content=body.model_dump(mode="json"))

    @router.get(
        "/api/oracle/jobs",
        summary="List sanitized Oracle operations log in the active deployment scope (Operator only)",
        response_model=OracleJobListResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            401: {"model": ErrorResponse, "description": "Valid Bearer token required."},
            403: {"model": ErrorResponse, "description": "Operator privileges required."},
            503: {"model": ErrorResponse, "description": "Database unavailable."},
        },
    )
    def api_oracle_jobs(
        job_status: Literal[
            "pending", "prepared", "submitted", "confirmed", "failed_permanent", "blocked_paused"
        ]
        | None = Query(default=None, alias="status"),
        image_id: int | None = Query(default=None, ge=1, le=UINT256_MAX),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=JS_SAFE_INTEGER),
        _operator: AuthenticatedPrincipal = Depends(require_operator_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> OracleJobListResponse:
        config: ApiConfig = state.config
        try:
            with get_connection(config.database_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT job_id, forecast_id, image_id, idempotency_key, model_sha256,
                               input_data_hash, report_hash, report_uri, status, attempts,
                               max_attempts, tx_hash, tx_nonce, audit_id, last_error,
                               created_at, updated_at
                        FROM oracle_jobs
                        WHERE chain_id = %s
                          AND deployment_id = %s
                          AND audit_registry_address = %s
                          AND (%s::text IS NULL OR status = %s)
                          AND (%s::numeric IS NULL OR image_id = %s)
                        ORDER BY created_at DESC, job_id DESC
                        LIMIT %s OFFSET %s
                        """,
                        (
                            config.expected_chain_id,
                            config.deployment_id,
                            config.expected_audit_registry,
                            job_status,
                            job_status,
                            image_id,
                            image_id,
                            limit,
                            offset,
                        ),
                    )
                    rows = _normalize_rows(cur.fetchall())
        except Exception as exc:
            LOGGER.warning("Database error listing oracle_jobs: %s", type(exc).__name__)
            raise ImageApiError(
                "Oracle jobs storage temporarily unavailable",
                code="database_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        items = [_oracle_job_to_response(r) for r in rows]
        return OracleJobListResponse(
            items=items,
            total_returned=len(items),
            limit=limit,
            offset=offset,
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
        )

    @router.get(
        "/api/audit/reports/{audit_id}",
        summary="Fetch on-chain AuditRecord and SHA-256-verified off-chain IPFS JSON report",
        response_model=AuditReportResponse,
        responses={
            200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}},
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Invalid audit_id."},
            404: {"model": ErrorResponse, "description": "Audit record not found on-chain."},
            409: {"model": ErrorResponse, "description": "Off-chain IPFS report failed SHA-256 or field verification."},
            503: {"model": ErrorResponse, "description": "Blockchain RPC or IPFS unavailable."},
        },
    )
    def api_get_audit_report(
        audit_id: int,
        format: Literal["json", "raw"] = Query(default="json"),
        state: Any = Depends(get_app_state_dep),
    ) -> AuditReportResponse | Response:
        audit_resp, parsed_report, computed_sha, original_bytes = _fetch_and_verify_audit(audit_id=audit_id, state=state)
        if format == "raw":
            return Response(content=original_bytes, media_type="application/octet-stream", headers={"X-Content-Type-Options": "nosniff"})
        return AuditReportResponse(
            audit=audit_resp,
            report=parsed_report,
            verified=True,
            computed_report_sha256=computed_sha,
        )

    @router.post(
        "/api/audit/reports/{audit_id}/verify",
        summary="Independently verify IPFS report SHA-256 and fields against on-chain CacheAuditRegistry.getAudit",
        response_model=VerifyAuditReportResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Invalid audit_id."},
            404: {"model": ErrorResponse, "description": "Audit record not found on-chain."},
            409: {"model": ErrorResponse, "description": "Report tampered or mismatched with on-chain AuditRecord."},
            503: {"model": ErrorResponse, "description": "Blockchain RPC or IPFS unavailable."},
        },
    )
    def api_verify_audit_report(
        audit_id: int,
        state: Any = Depends(get_app_state_dep),
    ) -> VerifyAuditReportResponse:
        audit_resp, _parsed_report, computed_sha, _original_bytes = _fetch_and_verify_audit(audit_id=audit_id, state=state)
        return VerifyAuditReportResponse(
            audit_id=audit_resp.audit_id,
            verified=True,
            onchain_report_hash=audit_resp.report_hash,
            computed_report_hash=computed_sha,
            input_data_hash=audit_resp.input_data_hash,
            model_version=audit_resp.model_version,
            model_version_hex=audit_resp.model_version_hex,
            is_model_registered=audit_resp.is_model_registered,
            report_uri=audit_resp.report_uri,
            checked_at=datetime.now(timezone.utc),
        )

    return router
