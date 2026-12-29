"""FastAPI HTTP layer for Hybrid Storage (LAB3-09A + LAB3-09B + LAB3-09C)."""

from backend.api.app import (
    AppState,
    DeploymentScope,
    create_app,
    get_app_state,
    get_current_principal,
    get_deployment_scope,
    get_optional_principal,
    require_operator,
)
from backend.api.auth import (
    AuthError,
    AuthenticatedPrincipal,
    SessionClaims,
    build_sign_in_message,
    create_session_token,
    verify_session_token,
)
from backend.api.config import ApiConfig, ApiConfigError
from backend.api.images import (
    ImageApiError,
    MAX_IMAGE_PIXELS,
    MAX_UPLOAD_BYTES,
    confirm_upload_service,
    get_scoped_cold_dir,
    get_scoped_keys_dir,
    get_staging_keys_dir,
    reconcile_expired_pending_uploads,
    validate_image_payload,
)

__all__ = [
    "ApiConfig",
    "ApiConfigError",
    "AppState",
    "AuthError",
    "AuthenticatedPrincipal",
    "DeploymentScope",
    "ImageApiError",
    "MAX_IMAGE_PIXELS",
    "MAX_UPLOAD_BYTES",
    "SessionClaims",
    "build_sign_in_message",
    "confirm_upload_service",
    "create_app",
    "create_session_token",
    "get_app_state",
    "get_current_principal",
    "get_deployment_scope",
    "get_optional_principal",
    "get_scoped_cold_dir",
    "get_scoped_keys_dir",
    "get_staging_keys_dir",
    "reconcile_expired_pending_uploads",
    "require_operator",
    "validate_image_payload",
    "verify_session_token",
]
