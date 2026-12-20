"""Authenticated Notifications API over the OPT-5 ``notifications`` table (LAB3-09D).

The recipient is ALWAYS the wallet of the validated Bearer session; no wallet address is ever read
from the request. Every query is scoped to the active (chain_id, deployment_id), so users cannot see
or modify notifications of other wallets or other deployments (a foreign id yields 404, never 403).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query
from web3 import Web3

from backend.api.auth import AuthenticatedPrincipal
from backend.api.images import ImageApiError
from backend.api.schemas import (
    VALIDATION_ERROR_DOC,
    BIGINT_MAX,
    JS_SAFE_INTEGER,
    ErrorResponse,
    MarkAllNotificationsReadResponse,
    NotificationListResponse,
    NotificationResponse,
)
from backend.db import (
    count_unread_notifications,
    get_connection,
    list_notifications,
    mark_all_notifications_read,
    mark_notification_read,
)


def _to_response(row: dict[str, Any]) -> NotificationResponse:
    return NotificationResponse(
        notification_id=int(row["notification_id"]),
        event_name=str(row["event_name"]),
        contract_name=row["contract_name"],
        contract_address=Web3.to_checksum_address(row["contract_address"]),
        image_id=str(int(row["image_id"])) if row.get("image_id") is not None else None,
        audit_id=str(int(row["audit_id"])) if row.get("audit_id") is not None else None,
        tx_hash=str(row["tx_hash"]),
        block_number=int(row["block_number"]),
        log_index=int(row["log_index"]),
        payload=dict(row["payload_json"]),
        is_read=bool(row["is_read"]),
        created_at=row["created_at"],
    )


def build_notifications_router(
    *,
    get_app_state_dep: Callable[..., Any],
    get_current_principal_dep: Callable[..., AuthenticatedPrincipal],
) -> APIRouter:
    router = APIRouter(prefix="/api/notifications", tags=["Notifications"])
    auth_errors = {401: {"model": ErrorResponse, "description": "Missing or invalid Bearer session."}}

    @router.get(
        "",
        summary="List own contract-event notifications",
        response_model=NotificationListResponse,
        responses={**auth_errors, 422: VALIDATION_ERROR_DOC},
    )
    def api_list_notifications(
        unread_only: bool = Query(False, description="Return only unread notifications."),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0, le=JS_SAFE_INTEGER),
        principal: AuthenticatedPrincipal = Depends(get_current_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> NotificationListResponse:
        scope = state.scope
        wallet = principal.session.wallet_address
        with get_connection(state.config.database_url) as conn:
            rows = list_notifications(
                conn,
                chain_id=scope.chain_id,
                deployment_id=scope.deployment_id,
                recipient_address=wallet,
                unread_only=unread_only,
                limit=limit,
                offset=offset,
            )
            unread = count_unread_notifications(
                conn,
                chain_id=scope.chain_id,
                deployment_id=scope.deployment_id,
                recipient_address=wallet,
            )
        items = [_to_response(row) for row in rows]
        return NotificationListResponse(
            items=items,
            total_returned=len(items),
            unread_count=unread,
            limit=limit,
            offset=offset,
            chain_id=scope.chain_id,
            deployment_id=scope.deployment_id,
        )

    @router.post(
        "/read-all",
        summary="Mark all own notifications as read",
        response_model=MarkAllNotificationsReadResponse,
        responses=auth_errors,
    )
    def api_mark_all_read(
        principal: AuthenticatedPrincipal = Depends(get_current_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> MarkAllNotificationsReadResponse:
        scope = state.scope
        wallet = principal.session.wallet_address
        with get_connection(state.config.database_url) as conn:
            marked = mark_all_notifications_read(
                conn,
                chain_id=scope.chain_id,
                deployment_id=scope.deployment_id,
                recipient_address=wallet,
            )
            unread = count_unread_notifications(
                conn,
                chain_id=scope.chain_id,
                deployment_id=scope.deployment_id,
                recipient_address=wallet,
            )
        return MarkAllNotificationsReadResponse(marked_read=marked, unread_count=unread)

    @router.post(
        "/{notification_id}/read",
        summary="Mark one own notification as read (idempotent)",
        response_model=NotificationResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            **auth_errors,
            404: {"model": ErrorResponse, "description": "Notification not found for this wallet and deployment."},
        },
    )
    def api_mark_read(
        notification_id: int,
        principal: AuthenticatedPrincipal = Depends(get_current_principal_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> NotificationResponse:
        scope = state.scope
        if not 0 < notification_id <= BIGINT_MAX:
            raise ImageApiError("Notification not found", code="notification_not_found", status_code=404)
        with get_connection(state.config.database_url) as conn:
            row = mark_notification_read(
                conn,
                notification_id=notification_id,
                chain_id=scope.chain_id,
                deployment_id=scope.deployment_id,
                recipient_address=principal.session.wallet_address,
            )
        if row is None:
            raise ImageApiError("Notification not found", code="notification_not_found", status_code=404)
        return _to_response(row)

    return router
