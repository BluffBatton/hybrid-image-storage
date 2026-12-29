"""Wallet authentication (EIP-191 nonce challenge), HS256 JWT sessions, and live role checks (LAB3-09A).

Security invariants (docs/lab3/specification.md §7.1):
- Private keys of user wallets are NEVER transmitted to or stored on the server.
- Canonical Sign-In message is reconstructed strictly on the server from persisted auth_nonces
  + server ApiConfig; client-supplied message/roles/deployment are NEVER trusted.
- Nonce redemption is atomic in PostgreSQL (redeem_auth_nonce) and executes ONLY AFTER valid
  EIP-191 signature verification, preventing both replay attacks and DoS invalidation of active nonces.
- Session tokens use standard RFC 7519 HS256 JWT via stdlib hmac + hashlib.sha256 with constant-time
  verification and strict chainId/deploymentId/registry binding.
- Roles (especially Operator) are ALWAYS resolved live by the server/blockchain on each protected
  request (never trusted as static claims inside a token) and fail closed on RPC/DB errors.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from eth_account import Account
from eth_account.messages import encode_defunct
from web3 import Web3

from backend.api.config import ApiConfig
from backend.blockchain_client import DeploymentContext, has_oracle_role
from backend.db import (
    create_auth_nonce,
    get_auth_nonce,
    get_connection,
    list_images,
    redeem_auth_nonce,
)
from backend.db.queries import normalize_eth_address

LOGGER = logging.getLogger("hybrid_storage.api.auth")

JWT_ISSUER = "hybrid-storage-api"
DEFAULT_ADMIN_ROLE_BYTES32 = b"\x00" * 32
_CLOCK_SKEW_TOLERANCE_SECONDS = 5


class AuthError(RuntimeError):
    """Base authentication error carrying a safe client message and machine code."""

    def __init__(self, detail: str, *, code: str = "auth_error", status_code: int = 401) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class SessionClaims:
    """Verified identity and deployment-scope claims extracted from an HS256 Bearer token."""

    wallet_address: str  # canonical lowercase 0x...
    checksum_address: str
    chain_id: int
    deployment_id: str
    registry_address: str
    issued_at: datetime
    expires_at: datetime
    token_id: str


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Authenticated wallet with freshly resolved live roles (never cached from token)."""

    session: SessionClaims
    roles: tuple[str, ...]
    is_operator: bool
    has_owned_images: bool


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str) or not segment:
        raise AuthError("Malformed Bearer token", code="invalid_token")
    padding = "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(segment + padding)
    except Exception as exc:
        raise AuthError("Malformed Bearer token encoding", code="invalid_token") from exc


def build_sign_in_message(
    *,
    domain: str,
    wallet_address: str,
    chain_id: int,
    deployment_id: str,
    registry_address: str,
    nonce: str,
    issued_at: datetime,
    expires_at: datetime,
) -> str:
    """Build the exact deterministic EIP-191 canonical Sign-In message."""
    checksum_addr = Web3.to_checksum_address(normalize_eth_address(wallet_address, "address"))
    checksum_reg = Web3.to_checksum_address(normalize_eth_address(registry_address, "registry_address"))
    return (
        "Hybrid Storage Sign-In\n"
        f"Domain: {domain}\n"
        f"Address: {checksum_addr}\n"
        f"Chain ID: {int(chain_id)}\n"
        f"Deployment: {deployment_id}\n"
        f"Registry: {checksum_reg}\n"
        f"Nonce: {nonce}\n"
        f"Issued At: {_format_utc_iso(issued_at)}\n"
        f"Expires At: {_format_utc_iso(expires_at)}"
    )


def create_session_token(
    *,
    wallet_address: str,
    config: ApiConfig,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """Mint an RFC 7519 HS256 JWT bound strictly to wallet, chainId, deploymentId, and registry."""
    wallet_lower = normalize_eth_address(wallet_address, "wallet_address")
    issued_dt = (now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)).replace(
        microsecond=0
    )
    expires_dt = issued_dt + timedelta(seconds=config.auth_session_ttl_seconds)

    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "iss": JWT_ISSUER,
        "sub": wallet_lower,
        "cid": int(config.expected_chain_id),
        "dep": config.deployment_id,
        "reg": config.expected_image_registry,
        "iat": int(issued_dt.timestamp()),
        "exp": int(expires_dt.timestamp()),
        "jti": secrets.token_hex(16),
    }

    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(config.auth_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    token = f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"
    return token, expires_dt


def verify_session_token(
    token: str,
    *,
    config: ApiConfig,
    now: datetime | None = None,
) -> SessionClaims:
    """Verify HS256 signature, expiration, and strict chainId/deploymentId/registry binding."""
    if not isinstance(token, str) or token.count(".") != 2:
        raise AuthError("Invalid Bearer session token", code="invalid_token")

    header_b64, payload_b64, sig_b64 = token.split(".")
    try:
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    except UnicodeEncodeError as exc:
        raise AuthError("Invalid Bearer session token encoding", code="invalid_token") from exc
    expected_sig = hmac.new(config.auth_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    actual_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(actual_sig, expected_sig):
        raise AuthError("Invalid Bearer session token signature", code="invalid_token")

    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise AuthError("Corrupted Bearer token payload", code="invalid_token") from exc

    if not isinstance(header, dict) or header.get("alg") != "HS256" or header.get("typ") != "JWT":
        raise AuthError("Unsupported Bearer token header", code="invalid_token")
    if not isinstance(payload, dict) or payload.get("iss") != JWT_ISSUER:
        raise AuthError("Invalid Bearer token issuer", code="invalid_token")

    raw_sub = payload.get("sub")
    raw_cid = payload.get("cid")
    raw_dep = payload.get("dep")
    raw_reg = payload.get("reg")
    raw_iat = payload.get("iat")
    raw_exp = payload.get("exp")
    raw_jti = payload.get("jti")
    if (
        not isinstance(raw_sub, str)
        or not isinstance(raw_dep, str)
        or not isinstance(raw_reg, str)
        or not isinstance(raw_jti, str)
        or type(raw_cid) is not int
        or type(raw_iat) is not int
        or type(raw_exp) is not int
    ):
        raise AuthError("Missing or malformed Bearer token claims", code="invalid_token")

    try:
        wallet_lower = normalize_eth_address(raw_sub, "sub")
        cid = raw_cid
        dep = raw_dep
        reg = normalize_eth_address(raw_reg, "reg")
        iat_ts = raw_iat
        exp_ts = raw_exp
        jti = raw_jti
    except Exception as exc:
        raise AuthError("Missing or malformed Bearer token claims", code="invalid_token") from exc

    if not jti or exp_ts <= iat_ts:
        raise AuthError("Invalid Bearer token lifetime claims", code="invalid_token")

    now_utc = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    now_ts = int(now_utc.timestamp())
    if now_ts >= exp_ts:
        raise AuthError("Bearer session token has expired", code="token_expired")
    if iat_ts > now_ts + _CLOCK_SKEW_TOLERANCE_SECONDS:
        raise AuthError("Bearer session token issued in the future", code="invalid_token")

    if (
        cid != int(config.expected_chain_id)
        or dep != config.deployment_id
        or reg != config.expected_image_registry
    ):
        raise AuthError(
            "Bearer session token does not match the active chain or deployment scope",
            code="scope_mismatch",
        )

    return SessionClaims(
        wallet_address=wallet_lower,
        checksum_address=Web3.to_checksum_address(wallet_lower),
        chain_id=cid,
        deployment_id=dep,
        registry_address=reg,
        issued_at=datetime.fromtimestamp(iat_ts, tz=timezone.utc),
        expires_at=datetime.fromtimestamp(exp_ts, tz=timezone.utc),
        token_id=jti,
    )


def _has_onchain_operator_role(ctx: DeploymentContext | None, wallet_address: str) -> bool:
    """Fail-closed check for DEFAULT_ADMIN_ROLE or ORACLE_ROLE in CacheAuditRegistry."""
    if ctx is None:
        return False
    try:
        checksum = Web3.to_checksum_address(wallet_address)
        if has_oracle_role(ctx, checksum):
            return True
        is_admin = bool(
            ctx.cache_audit_registry.functions.hasRole(DEFAULT_ADMIN_ROLE_BYTES32, checksum).call()
        )
        return is_admin
    except Exception as exc:
        LOGGER.warning("On-chain operator role check failed (fail-closed): %s", type(exc).__name__)
        return False


def _wallet_owns_any_image(config: ApiConfig, wallet_address: str) -> bool:
    """Read-only contextual check for whether wallet currently owns at least one image in scope."""
    try:
        with get_connection(config.database_url) as conn:
            owned = list_images(
                conn,
                chain_id=config.expected_chain_id,
                deployment_id=config.deployment_id,
                registry_address=config.expected_image_registry,
                owner_address=wallet_address,
                limit=1,
            )
        return len(owned) > 0
    except Exception as exc:
        LOGGER.warning("Contextual owner lookup failed (fail-closed): %s", exc)
        return False


def resolve_wallet_roles(
    *,
    wallet_address: str,
    config: ApiConfig,
    deployment_ctx: DeploymentContext | None,
) -> tuple[tuple[str, ...], bool, bool]:
    """Resolve live roles ('user', contextual 'owner', fail-closed 'operator') on the server."""
    wallet_lower = normalize_eth_address(wallet_address, "wallet_address")
    roles: list[str] = ["user"]

    has_owned = _wallet_owns_any_image(config, wallet_lower)
    if has_owned:
        roles.append("owner")

    is_operator = (wallet_lower in config.operator_addresses) or _has_onchain_operator_role(
        deployment_ctx, wallet_lower
    )
    if is_operator:
        roles.append("operator")

    return tuple(roles), is_operator, has_owned


def issue_auth_nonce(
    *,
    wallet_address: str,
    config: ApiConfig,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Generate and persist a single-use 5-minute sign-in challenge in auth_nonces."""
    try:
        wallet_lower = normalize_eth_address(wallet_address, "address")
    except Exception as exc:
        raise AuthError("Invalid Ethereum wallet address", code="invalid_address", status_code=400) from exc

    issued_dt = (now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)).replace(
        microsecond=0
    )
    expires_dt = issued_dt + timedelta(seconds=config.auth_nonce_ttl_seconds)
    nonce = secrets.token_hex(24)  # 48 hex chars (192 bits entropy)

    with get_connection(config.database_url) as conn:
        create_auth_nonce(
            conn,
            nonce=nonce,
            wallet_address=wallet_lower,
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
            created_at=issued_dt,
            expires_at=expires_dt,
        )

    message = build_sign_in_message(
        domain=config.auth_domain,
        wallet_address=wallet_lower,
        chain_id=config.expected_chain_id,
        deployment_id=config.deployment_id,
        registry_address=config.expected_image_registry,
        nonce=nonce,
        issued_at=issued_dt,
        expires_at=expires_dt,
    )
    return {
        "address": Web3.to_checksum_address(wallet_lower),
        "chain_id": config.expected_chain_id,
        "deployment_id": config.deployment_id,
        "nonce": nonce,
        "message": message,
        "issued_at": issued_dt,
        "expires_at": expires_dt,
    }


def verify_wallet_signature_and_issue_session(
    *,
    wallet_address: str,
    signature: str,
    nonce: str,
    config: ApiConfig,
    deployment_ctx: DeploymentContext | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify EIP-191 signature against server-reconstructed message, atomically redeem nonce, issue JWT."""
    try:
        wallet_lower = normalize_eth_address(wallet_address, "address")
    except Exception as exc:
        raise AuthError("Invalid Ethereum wallet address", code="invalid_address", status_code=400) from exc

    cleaned_nonce = nonce.strip()
    cleaned_sig = signature.strip()
    if not (16 <= len(cleaned_nonce) <= 128):
        raise AuthError("Invalid nonce format", code="invalid_nonce", status_code=400)
    if not cleaned_sig.startswith("0x"):
        raise AuthError("Signature must be a 0x-prefixed hex string", code="invalid_signature", status_code=400)

    now_utc = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)

    with get_connection(config.database_url) as conn:
        stored = get_auth_nonce(conn, nonce=cleaned_nonce)
        if stored is None:
            raise AuthError("Nonce not found or invalid", code="invalid_nonce", status_code=401)
        if stored["used_at"] is not None:
            raise AuthError("Nonce has already been used", code="nonce_reused", status_code=401)
        if stored["expires_at"] <= now_utc:
            raise AuthError("Nonce has expired", code="nonce_expired", status_code=401)
        if (
            stored["wallet_address"] != wallet_lower
            or int(stored["chain_id"]) != int(config.expected_chain_id)
            or str(stored["deployment_id"]) != config.deployment_id
        ):
            raise AuthError(
                "Nonce does not match wallet address, chainId, or active deployment",
                code="nonce_scope_mismatch",
                status_code=401,
            )

        # Reconstruct canonical message STRICTLY from server-persisted nonce + server config.
        canonical_message = build_sign_in_message(
            domain=config.auth_domain,
            wallet_address=stored["wallet_address"],
            chain_id=int(stored["chain_id"]),
            deployment_id=str(stored["deployment_id"]),
            registry_address=config.expected_image_registry,
            nonce=str(stored["nonce"]),
            issued_at=stored["created_at"],
            expires_at=stored["expires_at"],
        )

        # Verify EIP-191 signature BEFORE redeeming nonce so invalid signatures cannot DoS-consume it.
        try:
            recovered = Account.recover_message(
                encode_defunct(text=canonical_message),
                signature=cleaned_sig,
            )
            recovered_lower = normalize_eth_address(recovered, "recovered_signer")
        except Exception as exc:
            raise AuthError("Invalid EIP-191 signature", code="invalid_signature", status_code=401) from exc

        if not hmac.compare_digest(recovered_lower, wallet_lower):
            raise AuthError(
                "Recovered signer does not match requested wallet address",
                code="signer_mismatch",
                status_code=401,
            )

        # Atomic conditional UPDATE in PostgreSQL: under concurrent duplicate requests, ONLY ONE succeeds!
        redeemed = redeem_auth_nonce(
            conn,
            nonce=cleaned_nonce,
            wallet_address=wallet_lower,
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
            now=now_utc,
        )
        if redeemed is None:
            raise AuthError(
                "Nonce has already been redeemed or expired",
                code="nonce_reused",
                status_code=401,
            )

    roles, is_operator, has_owned = resolve_wallet_roles(
        wallet_address=wallet_lower,
        config=config,
        deployment_ctx=deployment_ctx,
    )
    token, expires_dt = create_session_token(wallet_address=wallet_lower, config=config, now=now_utc)
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_at": expires_dt,
        "address": Web3.to_checksum_address(wallet_lower),
        "chain_id": config.expected_chain_id,
        "deployment_id": config.deployment_id,
        "roles": list(roles),
        "is_operator": is_operator,
        "has_owned_images": has_owned,
    }
