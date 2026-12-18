"""Comprehensive automated tests for LAB3-09A: FastAPI foundation, Health & Wallet Auth.

Uses:
- Real isolated PostgreSQL 18 test database (TEST_DATABASE_URL / image_storage_test) with
  dedicated role verification (no mocked replay protection).
- Real ephemeral EIP-191 signatures via eth_account (zero hardcoded private keys).
- FastAPI TestClient exercising real lifespan, CORS, OpenAPI, and Bearer authentication.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi import Depends
from fastapi.testclient import TestClient
from web3 import Web3

from backend.api import (
    ApiConfig,
    ApiConfigError,
    AuthError,
    AuthenticatedPrincipal,
    build_sign_in_message,
    create_app,
    create_session_token,
    require_operator,
    verify_session_token,
)
from backend.api.health import _probe_ethereum
from backend.blockchain_client import LOCAL_CHAIN_ID, SEPOLIA_CHAIN_ID, load_env_file
from backend.db import (
    assert_test_database_url,
    create_auth_nonce,
    get_connection,
    init_test_schema,
    insert_image,
    truncate_test_tables,
)
from ml.config import REPO_ROOT
from oracle.preparation import load_verified_oracle_forecaster

TEST_AUTH_SECRET = "TestOnlyHighEntropySessionSecret_9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c"
TEST_RPC_SECRET_TOKEN = "alchemy_super_secret_rpc_token_9988776655"
REG_IMG_ADDR = "0x5FbDB2315678afecb367f032d93F642f64180aa3"
REG_ACCESS_ADDR = "0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512"
REG_AUDIT_ADDR = "0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0"
DEP_MAIN = "lab3-09a-test-dep-a"
DEP_OTHER = "lab3-09a-test-dep-b"


def _resolve_test_db_url() -> str:
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / ".env")
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL is not set; start local PostgreSQL 18 first.")
    assert_test_database_url(url)
    return url


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = _resolve_test_db_url()
    params = assert_test_database_url(url)
    with get_connection(url) as conn:
        init_test_schema(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return url


@pytest.fixture()
def clean_db(test_db_url: str) -> str:
    params = assert_test_database_url(test_db_url)
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return test_db_url


@pytest.fixture(scope="session")
def verified_forecaster():
    return load_verified_oracle_forecaster()


@pytest.fixture()
def manifest_file(tmp_path: Path) -> Path:
    manifest = {
        "network": "localhost",
        "chainId": LOCAL_CHAIN_ID,
        "contracts": {
            "ImageRegistry": {"address": REG_IMG_ADDR, "artifact": "contracts/artifacts/contracts/ImageRegistry.sol/ImageRegistry.json"},
            "AccessPayment": {"address": REG_ACCESS_ADDR, "artifact": "contracts/artifacts/contracts/AccessPayment.sol/AccessPayment.json"},
            "CacheAuditRegistry": {"address": REG_AUDIT_ADDR, "artifact": "contracts/artifacts/contracts/CacheAuditRegistry.sol/CacheAuditRegistry.json"},
        },
    }
    p = tmp_path / "local-deployment.json"
    p.write_text(json.dumps(manifest), encoding="utf-8")
    return p


class _FakeCall:
    def __init__(self, value: Any = None, exc: Exception | None = None) -> None:
        self._value = value
        self._exc = exc

    def call(self) -> Any:
        if self._exc is not None:
            raise self._exc
        return self._value


class _FakeAuditFunctions:
    def __init__(
        self,
        *,
        active_oracle: str,
        admin_addresses: set[str] | None = None,
        oracle_addresses: set[str] | None = None,
        paused: bool = False,
        fail_role_check: bool = False,
    ) -> None:
        self._active_oracle = Web3.to_checksum_address(active_oracle)
        self._admins = {a.lower() for a in (admin_addresses or set())}
        self._oracles = {a.lower() for a in (oracle_addresses or {active_oracle})}
        self._paused = paused
        self._fail_role_check = fail_role_check
        self._oracle_role = b"\x11" * 32

    def activeOracle(self) -> _FakeCall:
        return _FakeCall(self._active_oracle)

    def paused(self) -> _FakeCall:
        return _FakeCall(self._paused)

    def ORACLE_ROLE(self) -> _FakeCall:
        if self._fail_role_check:
            return _FakeCall(exc=RuntimeError("RPC timeout during ORACLE_ROLE"))
        return _FakeCall(self._oracle_role)

    def hasRole(self, role: bytes, account: str) -> _FakeCall:
        if self._fail_role_check:
            return _FakeCall(exc=RuntimeError("RPC timeout during hasRole"))
        acct = account.lower()
        if role == self._oracle_role:
            return _FakeCall(acct in self._oracles)
        if role == b"\x00" * 32:
            return _FakeCall(acct in self._admins)
        return _FakeCall(False)


class _FakeContract:
    def __init__(self, address: str, functions: Any = None) -> None:
        self.address = Web3.to_checksum_address(address)
        self.functions = functions


class _FakeEth:
    def __init__(self, chain_id: int = LOCAL_CHAIN_ID, block_number: int = 12, bytecode: bytes = b"\x60\x80") -> None:
        self.chain_id = chain_id
        self.block_number = block_number
        self._bytecode = bytecode

    def get_code(self, _addr: str) -> bytes:
        return self._bytecode


class _FakeW3:
    def __init__(self, chain_id: int = LOCAL_CHAIN_ID, block_number: int = 12, bytecode: bytes = b"\x60\x80") -> None:
        self.eth = _FakeEth(chain_id=chain_id, block_number=block_number, bytecode=bytecode)


class _FakeDeploymentCtx:
    def __init__(
        self,
        *,
        active_oracle: str,
        admin_addresses: set[str] | None = None,
        oracle_addresses: set[str] | None = None,
        paused: bool = False,
        fail_role_check: bool = False,
        chain_id: int = LOCAL_CHAIN_ID,
    ) -> None:
        self.chain_id = chain_id
        self.w3 = _FakeW3(chain_id=chain_id)
        self.image_registry = _FakeContract(REG_IMG_ADDR)
        self.access_payment = _FakeContract(REG_ACCESS_ADDR)
        self.cache_audit_registry = _FakeContract(
            REG_AUDIT_ADDR,
            functions=_FakeAuditFunctions(
                active_oracle=active_oracle,
                admin_addresses=admin_addresses,
                oracle_addresses=oracle_addresses,
                paused=paused,
                fail_role_check=fail_role_check,
            ),
        )


def _make_config(
    *,
    db_url: str,
    manifest_file: Path,
    deployment_id: str = DEP_MAIN,
    chain_id: int = LOCAL_CHAIN_ID,
    operator_addresses: frozenset[str] = frozenset(),
    session_ttl: int = 3600,
    rpc_url: str = f"https://rpc.example.invalid/v2/{TEST_RPC_SECRET_TOKEN}",
) -> ApiConfig:
    return ApiConfig(
        host="127.0.0.1",
        port=8000,
        workers=1,
        network="localhost" if chain_id == LOCAL_CHAIN_ID else "sepolia",
        expected_chain_id=chain_id,
        deployment_id=deployment_id,
        deployment_manifest_path=manifest_file,
        expected_image_registry=REG_IMG_ADDR.lower(),
        expected_access_payment=REG_ACCESS_ADDR.lower(),
        expected_audit_registry=REG_AUDIT_ADDR.lower(),
        database_url=db_url,
        ethereum_rpc_url=rpc_url,
        ipfs_api_url="http://127.0.0.1:5001/api/v0",
        cache_capacity_bytes=1024 * 1024,
        cold_storage_dir=manifest_file.parent / "cold",
        file_keys_dir=manifest_file.parent / "keys",
        oracle_artifacts_dir=manifest_file.parent / "oracle",
        artifacts_dir=REPO_ROOT / "ml" / "artifacts",
        trusted_manifest_path=REPO_ROOT / "ml" / "trusted_artifacts.json",
        auth_secret=TEST_AUTH_SECRET,
        auth_session_ttl_seconds=session_ttl,
        operator_addresses=operator_addresses,
        allow_degraded_startup=True,
    )


def _sign_message(acct: Any, message: str) -> str:
    signed = acct.sign_message(encode_defunct(text=message))
    sig_hex = signed.signature.hex()
    return sig_hex if sig_hex.startswith("0x") else "0x" + sig_hex


# ---------------------------------------------------------------------------
# 1. Startup, Config Hardening & OpenAPI Validity
# ---------------------------------------------------------------------------


def test_config_validation_rejects_weak_secret_multi_worker_and_wildcard_cors(
    clean_db: str, manifest_file: Path
) -> None:
    base_env = {
        "DATABASE_URL": clean_db,
        "DEPLOYMENT_MANIFEST_PATH": str(manifest_file),
        "DEPLOYMENT_ID": DEP_MAIN,
        "API_AUTH_SECRET": TEST_AUTH_SECRET,
        "API_WORKERS": "1",
        "API_NETWORK": "localhost",
    }
    cfg = ApiConfig.from_env(base_env, load_dotenv=False)
    assert cfg.workers == 1
    assert cfg.expected_chain_id == LOCAL_CHAIN_ID
    assert cfg.deployment_id == DEP_MAIN
    # Secrets must NEVER appear in repr(config)!
    cfg_repr = repr(cfg)
    assert TEST_AUTH_SECRET not in cfg_repr
    assert "image_app_test" not in cfg_repr

    # Placeholder / short auth secret rejected fail-closed.
    for bad_secret in ("", "CHANGE_ME_LOCAL_SESSION_SECRET", "short_secret", "a" * 40):
        with pytest.raises(ApiConfigError):
            ApiConfig.from_env({**base_env, "API_AUTH_SECRET": bad_secret}, load_dotenv=False)

    # API_WORKERS != 1 rejected (in-process RAMCache requires single worker).
    with pytest.raises(ApiConfigError, match="API_WORKERS"):
        ApiConfig.from_env({**base_env, "API_WORKERS": "2"}, load_dotenv=False)

    # Wildcard CORS forbidden.
    with pytest.raises(ApiConfigError, match="CORS"):
        ApiConfig.from_env({**base_env, "API_CORS_ORIGINS": "*"}, load_dotenv=False)

    # Chain ID mismatch rejected.
    with pytest.raises(ApiConfigError, match="EXPECTED_CHAIN_ID"):
        ApiConfig.from_env({**base_env, "EXPECTED_CHAIN_ID": str(SEPOLIA_CHAIN_ID)}, load_dotenv=False)


def test_app_startup_and_openapi_schema_and_docs_valid(
    clean_db: str, manifest_file: Path, verified_forecaster
) -> None:
    oracle_acct = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file)
    ctx = _FakeDeploymentCtx(active_oracle=oracle_acct.address)
    app = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )

    with TestClient(app) as client:
        # 1) /openapi.json valid OpenAPI 3.x with all LAB3-09A routes and BearerAuth scheme!
        spec_resp = client.get("/openapi.json")
        assert spec_resp.status_code == 200
        spec = spec_resp.json()
        assert spec["openapi"].startswith("3.")
        assert spec["info"]["title"] == "Hybrid Storage API"
        paths = spec["paths"]
        for expected_path in ("/api/health", "/api/auth/nonce", "/api/auth/verify", "/api/auth/me"):
            assert expected_path in paths
        sec_schemes = spec["components"]["securitySchemes"]
        assert "BearerAuth" in sec_schemes
        assert sec_schemes["BearerAuth"]["type"] == "http"
        assert sec_schemes["BearerAuth"]["scheme"] == "bearer"

        # 2) /docs Swagger UI loads cleanly!
        docs_resp = client.get("/docs")
        assert docs_resp.status_code == 200
        assert "swagger-ui" in docs_resp.text.lower()

        # 3) CORS restricts to configured Vite origin and rejects arbitrary origin.
        cors_ok = client.options(
            "/api/health",
            headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
        )
        assert cors_ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
        cors_bad = client.options(
            "/api/health",
            headers={"Origin": "https://evil.example.com", "Access-Control-Request-Method": "GET"},
        )
        assert "access-control-allow-origin" not in cors_bad.headers


# ---------------------------------------------------------------------------
# 2. Health Endpoint (Healthy, Degraded, Unavailable & Secret Redaction)
# ---------------------------------------------------------------------------


def test_framework_and_unexpected_http_errors_are_sanitized(clean_db: str, manifest_file: Path, caplog) -> None:
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file)
    app = create_app(cfg, skip_schema_init=True)
    private_detail = "simulated private configuration at C:/fixture/internal"

    @app.get("/api/_test/unexpected", include_in_schema=False)
    def unexpected() -> None:
        raise RuntimeError(private_detail)

    with TestClient(app) as client:
        error = client.get("/api/_test/unexpected")
        assert error.status_code == 500
        assert error.json() == {"detail": "Internal server error", "code": "internal_error"}
        assert private_detail not in caplog.text
        assert client.get("/api/_test/missing").json()["code"] == "http_404"
        assert client.post("/api/health").json()["code"] == "http_405"


def test_health_all_components_healthy_and_no_secrets_leaked(
    clean_db: str, manifest_file: Path, verified_forecaster
) -> None:
    oracle_acct = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file)
    ctx = _FakeDeploymentCtx(active_oracle=oracle_acct.address)
    app = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )

    with TestClient(app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "healthy"
        assert body["chain_id"] == LOCAL_CHAIN_ID
        assert body["deployment_id"] == DEP_MAIN
        c = body["components"]
        assert c["api"]["status"] == "healthy" and c["api"]["workers"] == 1
        assert c["postgresql"]["status"] == "healthy"
        assert c["ipfs"]["status"] == "healthy" and c["ipfs"]["version"] == "0.43.1"
        assert c["ethereum_rpc"]["status"] == "healthy" and c["ethereum_rpc"]["actual_chain_id"] == LOCAL_CHAIN_ID
        assert c["ml_model"]["status"] == "healthy" and c["ml_model"]["sha256_verified"] is True
        assert c["ml_model"]["model_sha256"] == verified_forecaster.model_sha256
        assert c["oracle"]["status"] == "healthy" and c["oracle"]["signer_ready"] is True

        raw_text = resp.text
        assert TEST_AUTH_SECRET not in raw_text
        assert TEST_RPC_SECRET_TOKEN not in raw_text
        assert "postgresql://" not in raw_text
        assert str(REPO_ROOT) not in raw_text


def test_health_reports_degraded_when_ipfs_down_and_503_when_postgres_down(
    clean_db: str, manifest_file: Path, verified_forecaster
) -> None:
    oracle_acct = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file)
    ctx = _FakeDeploymentCtx(active_oracle=oracle_acct.address)

    # Case A: IPFS unreachable -> 200 with overall "degraded" and ipfs "unavailable" (no fake healthy!).
    def failing_ipfs(*_a, **_kw) -> str:
        raise ConnectionError(f"Dial failed to http://127.0.0.1:5001 ({TEST_RPC_SECRET_TOKEN})")

    app_degraded = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=None,
        ipfs_version_fn=failing_ipfs,
        skip_schema_init=True,
    )
    with TestClient(app_degraded) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["components"]["postgresql"]["status"] == "healthy"
        assert body["components"]["ipfs"]["status"] == "unavailable"
        assert body["components"]["oracle"]["status"] == "degraded"
        # Raw exception string and secret token MUST NOT leak!
        assert TEST_RPC_SECRET_TOKEN not in resp.text

    # Case B: PostgreSQL unreachable -> 503 with overall "unavailable" and no DSN/password leak!
    def failing_pg(db_url: str) -> dict[str, Any]:
        raise RuntimeError(f"Connection refused for {db_url}")

    app_down = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        db_health_fn=failing_pg,
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )
    with TestClient(app_down) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "unavailable"
        assert body["components"]["postgresql"]["status"] == "unavailable"
        assert "postgresql://" not in resp.text
        assert clean_db not in resp.text


# ---------------------------------------------------------------------------
# 3. Wallet Auth: Nonce, EIP-191 Sign-In, Wrong Signer, Expiry, Replay, Concurrency
# ---------------------------------------------------------------------------


def test_wallet_auth_full_flow_wrong_signer_expiry_and_replay_protection(
    clean_db: str, manifest_file: Path, verified_forecaster
) -> None:
    user_acct = Account.create()
    other_acct = Account.create()
    oracle_acct = Account.create()

    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file)
    ctx = _FakeDeploymentCtx(active_oracle=oracle_acct.address)
    app = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )

    with TestClient(app) as client:
        # 1) Invalid address rejected cleanly.
        bad_addr = client.get("/api/auth/nonce", params={"address": "0x1234"})
        assert bad_addr.status_code in (400, 422)

        # 2) Valid nonce generation (5-min TTL, canonical Sign-In message, persisted in auth_nonces).
        nonce_resp = client.get("/api/auth/nonce", params={"address": user_acct.address})
        assert nonce_resp.status_code == 200
        ndata = nonce_resp.json()
        assert ndata["address"] == user_acct.address
        assert ndata["chain_id"] == LOCAL_CHAIN_ID
        assert ndata["deployment_id"] == DEP_MAIN
        assert len(ndata["nonce"]) == 48
        assert "Hybrid Storage Sign-In" in ndata["message"]
        assert ndata["nonce"] in ndata["message"]
        issued_dt = datetime.fromisoformat(ndata["issued_at"].replace("Z", "+00:00"))
        expires_dt = datetime.fromisoformat(ndata["expires_at"].replace("Z", "+00:00"))
        assert int((expires_dt - issued_dt).total_seconds()) == 300

        # 3) Signature by ANOTHER wallet is rejected (401) AND does NOT consume the rightful user's nonce!
        wrong_sig = _sign_message(other_acct, ndata["message"])
        wrong_resp = client.post(
            "/api/auth/verify",
            json={"address": user_acct.address, "signature": wrong_sig, "nonce": ndata["nonce"]},
        )
        assert wrong_resp.status_code == 401
        assert wrong_resp.json()["code"] == "signer_mismatch"

        # 4) Valid EIP-191 signature by user_acct succeeds and issues Bearer session token!
        valid_sig = _sign_message(user_acct, ndata["message"])
        ok_resp = client.post(
            "/api/auth/verify",
            json={"address": user_acct.address, "signature": valid_sig, "nonce": ndata["nonce"]},
        )
        assert ok_resp.status_code == 200
        vdata = ok_resp.json()
        assert vdata["token_type"] == "bearer"
        assert vdata["address"] == user_acct.address
        assert vdata["roles"] == ["user"]
        assert vdata["is_operator"] is False
        assert vdata["has_owned_images"] is False
        token = vdata["access_token"]

        # 5) Reusing the SAME nonce is rejected (401 nonce_reused) against real PostgreSQL!
        replay_resp = client.post(
            "/api/auth/verify",
            json={"address": user_acct.address, "signature": valid_sig, "nonce": ndata["nonce"]},
        )
        assert replay_resp.status_code == 401
        assert replay_resp.json()["code"] == "nonce_reused"

        # 6) /api/auth/me works with valid Bearer token and protects against unauthorized access!
        me_ok = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me_ok.status_code == 200
        assert me_ok.json()["address"] == user_acct.address
        assert me_ok.json()["roles"] == ["user"]
        assert me_ok.json()["is_operator"] is False

        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/auth/me", headers={"Authorization": "Basic abc"}).status_code == 401

        # 7) Expired nonce in real PostgreSQL is rejected (401 nonce_expired)!
        expired_nonce = secrets.token_hex(24)
        old_created = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=10)
        old_expires = old_created + timedelta(minutes=5)
        with get_connection(clean_db) as conn:
            create_auth_nonce(
                conn,
                nonce=expired_nonce,
                wallet_address=user_acct.address.lower(),
                chain_id=LOCAL_CHAIN_ID,
                deployment_id=DEP_MAIN,
                created_at=old_created,
                expires_at=old_expires,
            )
        exp_msg = build_sign_in_message(
            domain=cfg.auth_domain,
            wallet_address=user_acct.address,
            chain_id=LOCAL_CHAIN_ID,
            deployment_id=DEP_MAIN,
            registry_address=REG_IMG_ADDR,
            nonce=expired_nonce,
            issued_at=old_created,
            expires_at=old_expires,
        )
        exp_sig = _sign_message(user_acct, exp_msg)
        exp_resp = client.post(
            "/api/auth/verify",
            json={"address": user_acct.address, "signature": exp_sig, "nonce": expired_nonce},
        )
        assert exp_resp.status_code == 401
        assert exp_resp.json()["code"] == "nonce_expired"


def test_concurrent_nonce_redemption_allows_strictly_one_success_in_postgres(
    clean_db: str, manifest_file: Path, verified_forecaster
) -> None:
    """6 parallel threads submitting the exact same valid EIP-191 signature: strictly 1 succeeds, 5 fail 401."""
    user_acct = Account.create()
    oracle_acct = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file)
    ctx = _FakeDeploymentCtx(active_oracle=oracle_acct.address)
    app = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )

    with TestClient(app) as client:
        ndata = client.get("/api/auth/nonce", params={"address": user_acct.address}).json()
        valid_sig = _sign_message(user_acct, ndata["message"])
        payload = {"address": user_acct.address, "signature": valid_sig, "nonce": ndata["nonce"]}

        n_workers = 6
        barrier = threading.Barrier(n_workers)

        def attempt_verify(_idx: int) -> int:
            barrier.wait(timeout=5.0)
            r = client.post("/api/auth/verify", json=payload)
            return r.status_code

        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            statuses = list(pool.map(attempt_verify, range(n_workers)))

    assert statuses.count(200) == 1
    assert statuses.count(401) == n_workers - 1


# ---------------------------------------------------------------------------
# 4. Bearer Token Security, Scope Isolation & Live Role Enforcement
# ---------------------------------------------------------------------------


def test_bearer_token_tampering_expiry_and_chain_deployment_isolation(
    clean_db: str, manifest_file: Path, verified_forecaster
) -> None:
    user_acct = Account.create()
    oracle_acct = Account.create()

    cfg_a = _make_config(db_url=clean_db, manifest_file=manifest_file, deployment_id=DEP_MAIN)
    cfg_b = _make_config(db_url=clean_db, manifest_file=manifest_file, deployment_id=DEP_OTHER)
    cfg_sepolia = _make_config(
        db_url=clean_db,
        manifest_file=manifest_file,
        deployment_id=DEP_MAIN,
        chain_id=SEPOLIA_CHAIN_ID,
    )
    ctx = _FakeDeploymentCtx(active_oracle=oracle_acct.address)

    app_a = create_app(
        cfg_a,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )
    app_b = create_app(
        cfg_b,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )

    with TestClient(app_a) as client_a, TestClient(app_b) as client_b:
        # 1) Nonce issued on deployment A CANNOT be redeemed on deployment B!
        ndata_a = client_a.get("/api/auth/nonce", params={"address": user_acct.address}).json()
        sig_a = _sign_message(user_acct, ndata_a["message"])
        cross_dep_verify = client_b.post(
            "/api/auth/verify",
            json={"address": user_acct.address, "signature": sig_a, "nonce": ndata_a["nonce"]},
        )
        assert cross_dep_verify.status_code == 401
        assert cross_dep_verify.json()["code"] == "nonce_scope_mismatch"

        # 2) Valid token from deployment A works on A, but is REJECTED on deployment B!
        ok_a = client_a.post(
            "/api/auth/verify",
            json={"address": user_acct.address, "signature": sig_a, "nonce": ndata_a["nonce"]},
        )
        assert ok_a.status_code == 200
        token_a = ok_a.json()["access_token"]
        assert client_a.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a}"}).status_code == 200

        cross_dep_me = client_b.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a}"})
        assert cross_dep_me.status_code == 401
        assert cross_dep_me.json()["code"] == "scope_mismatch"

        # 3) Token minted for Sepolia chainId is REJECTED on localhost (31337) even with identical secret!
        tok_sepolia, _ = create_session_token(wallet_address=user_acct.address, config=cfg_sepolia)
        cross_chain_me = client_a.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_sepolia}"})
        assert cross_chain_me.status_code == 401
        assert cross_chain_me.json()["code"] == "scope_mismatch"

        # 4) Tampered payload / signature / alg=none token is REJECTED (401)!
        h_b64, p_b64, s_b64 = token_a.split(".")
        tampered_sig = f"{h_b64}.{p_b64}.{s_b64[:-2]}AA"
        assert client_a.get("/api/auth/me", headers={"Authorization": f"Bearer {tampered_sig}"}).status_code == 401

        none_hdr = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode("ascii")
        assert client_a.get("/api/auth/me", headers={"Authorization": f"Bearer {none_hdr}.{p_b64}."}).status_code == 401

        # 5) Expired Bearer token is REJECTED (401 token_expired)!
        expired_tok, _ = create_session_token(
            wallet_address=user_acct.address,
            config=cfg_a,
            now=datetime.now(timezone.utc) - timedelta(hours=2),
        )
        exp_me = client_a.get("/api/auth/me", headers={"Authorization": f"Bearer {expired_tok}"})
        assert exp_me.status_code == 401
        assert exp_me.json()["code"] == "token_expired"


def test_live_role_resolution_operator_guard_and_fail_closed_on_rpc_error(
    clean_db: str, manifest_file: Path, verified_forecaster
) -> None:
    regular_user = Account.create()
    onchain_admin = Account.create()
    oracle_acct = Account.create()
    allowlist_op = Account.create()

    cfg = _make_config(
        db_url=clean_db,
        manifest_file=manifest_file,
        operator_addresses=frozenset({allowlist_op.address.lower()}),
    )
    ctx = _FakeDeploymentCtx(
        active_oracle=oracle_acct.address,
        admin_addresses={onchain_admin.address},
        oracle_addresses={oracle_acct.address},
    )
    app = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,
        oracle_service=object(),  # type: ignore[arg-type]
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )

    @app.get("/api/_test/operator-only")
    def _op_probe(principal: AuthenticatedPrincipal = Depends(require_operator)) -> dict[str, Any]:
        return {"operator": principal.session.checksum_address}

    with TestClient(app) as client:
        # 1) Regular user does NOT get Operator and receives 403 on operator-only route!
        tok_user, _ = create_session_token(wallet_address=regular_user.address, config=cfg)
        me_u = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_user}"}).json()
        assert me_u["roles"] == ["user"] and me_u["is_operator"] is False
        assert client.get("/api/_test/operator-only", headers={"Authorization": f"Bearer {tok_user}"}).status_code == 403

        # 2) When regular user owns an image in PostgreSQL, contextual 'owner' appears (still NOT 'operator'!).
        with get_connection(clean_db) as conn:
            insert_image(
                conn,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id=DEP_MAIN,
                registry_address=REG_IMG_ADDR,
                image_id=1,
                owner_address=regular_user.address,
                title="Owned Image #1",
                mime_type="image/png",
                size_bytes=100,
                encrypted_size_bytes=133,
                cid="bafkreiownerimg1",
                original_hash="a" * 64,
                cold_path="runtime/cold/owned.enc",
            )
        me_owner = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_user}"}).json()
        assert me_owner["roles"] == ["user", "owner"] and me_owner["is_operator"] is False and me_owner["has_owned_images"] is True

        # 3) On-chain DEFAULT_ADMIN_ROLE & ORACLE_ROLE & OPERATOR_ADDRESSES allowlist all resolve 'operator'!
        for op_acct in (onchain_admin, oracle_acct, allowlist_op):
            tok_op, _ = create_session_token(wallet_address=op_acct.address, config=cfg)
            me_op = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_op}"}).json()
            assert me_op["is_operator"] is True and "operator" in me_op["roles"]
            assert client.get("/api/_test/operator-only", headers={"Authorization": f"Bearer {tok_op}"}).status_code == 200

        # 4) Live revocation: removing onchain_admin from contract immediately strips Operator on EXISTING token!
        tok_admin, _ = create_session_token(wallet_address=onchain_admin.address, config=cfg)
        ctx.cache_audit_registry.functions._admins.clear()
        me_revoked = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_admin}"}).json()
        assert me_revoked["is_operator"] is False and "operator" not in me_revoked["roles"]
        assert client.get("/api/_test/operator-only", headers={"Authorization": f"Bearer {tok_admin}"}).status_code == 403

        # 5) Fail-closed on RPC error: RPC timeout during role check NEVER grants Operator!
        ctx.cache_audit_registry.functions._fail_role_check = True
        tok_oracle, _ = create_session_token(wallet_address=oracle_acct.address, config=cfg)
        me_err = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_oracle}"}).json()
        assert me_err["is_operator"] is False and "operator" not in me_err["roles"]
        assert client.get("/api/_test/operator-only", headers={"Authorization": f"Bearer {tok_oracle}"}).status_code == 403


def test_jwt_strict_alg_none_type_checks_and_non_ascii_never_500(
    clean_db: str, manifest_file: Path, verified_forecaster
) -> None:
    """LAB3-09A-GATE regression: alg=none, wrong iss, bool/string numeric claims, and non-ASCII return 401 (never 500)."""
    import base64
    import hashlib
    import hmac

    acct = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file)
    now_ts = int(datetime.now(timezone.utc).timestamp())
    valid_payload = {
        "iss": "hybrid-storage-api",
        "sub": acct.address.lower(),
        "cid": LOCAL_CHAIN_ID,
        "dep": DEP_MAIN,
        "reg": REG_IMG_ADDR,
        "iat": now_ts,
        "exp": now_ts + 3600,
        "jti": "0123456789abcdef0123456789abcdef",
    }

    def _mint_raw(header_obj: Any, payload_obj: Any, *, sign: bool = True) -> str:
        hb = base64.urlsafe_b64encode(json.dumps(header_obj).encode("utf-8")).rstrip(b"=").decode("ascii")
        pb = base64.urlsafe_b64encode(json.dumps(payload_obj).encode("utf-8")).rstrip(b"=").decode("ascii")
        if not sign:
            return f"{hb}.{pb}."
        sig = hmac.new(cfg.auth_secret.encode("utf-8"), f"{hb}.{pb}".encode("ascii"), hashlib.sha256).digest()
        sb = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
        return f"{hb}.{pb}.{sb}"

    bad_tokens = [
        # alg=none unsigned and signed
        _mint_raw({"alg": "none", "typ": "JWT"}, valid_payload, sign=False),
        _mint_raw({"alg": "none", "typ": "JWT"}, valid_payload, sign=True),
        _mint_raw({"alg": "HS512", "typ": "JWT"}, valid_payload, sign=True),
        # wrong issuer
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "iss": "other-issuer"}),
        # boolean/string coerced numeric claims
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "cid": True}),
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "cid": str(LOCAL_CHAIN_ID)}),
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "exp": str(now_ts + 3600)}),
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "iat": True}),
        # future iat & exp <= iat
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "iat": now_ts + 600, "exp": now_ts + 3600}),
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "iat": now_ts, "exp": now_ts}),
        # non-dict JSON payload & non-string dep/jti
        _mint_raw({"alg": "HS256", "typ": "JWT"}, ["not", "a", "dict"]),
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "dep": 12345}),
        _mint_raw({"alg": "HS256", "typ": "JWT"}, {**valid_payload, "reg": "0x" + "f" * 40}),
        # non-ASCII token (previously raised UnicodeEncodeError -> 500)
        "header.пэйлоад.sig",
    ]

    for tok in bad_tokens:
        with pytest.raises(AuthError):
            verify_session_token(tok, config=cfg)

    app = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=_FakeDeploymentCtx(active_oracle=Account.create().address),
        oracle_service=None,
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )
    with TestClient(app) as client:
        for tok in bad_tokens:
            if not tok.isascii():
                continue  # HTTP/1.1 headers are latin-1; verify_session_token already verified above
            resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok}"})
            assert resp.status_code == 401, f"Expected 401 for malformed token, got {resp.status_code}"
        # Raw Latin-1 non-ASCII bytes in Authorization header MUST return 401 (never 500!)
        resp_latin1 = client.get("/api/auth/me", headers=[(b"authorization", b"Bearer abc.\xe9\xe9\xe9.xyz")])
        assert resp_latin1.status_code == 401


def test_manifest_identity_and_live_code_checks(clean_db: str, manifest_file: Path) -> None:
    env = {
        "DATABASE_URL": clean_db,
        "DEPLOYMENT_MANIFEST_PATH": str(manifest_file),
        "API_AUTH_SECRET": TEST_AUTH_SECRET,
    }
    raw = manifest_file.read_bytes() + b"\r\n"
    manifest_file.write_bytes(raw)
    config = ApiConfig.from_env(env, load_dotenv=False)
    assert config.deployment_id == "localhost-" + hashlib.sha256(raw).hexdigest()[:12]
    ctx = _FakeDeploymentCtx(active_oracle=REG_AUDIT_ADDR)
    seen = []

    def get_code(address: str) -> bytes:
        seen.append(address)
        return b"" if address == Web3.to_checksum_address(REG_ACCESS_ADDR) else b"code"

    ctx.w3.eth.get_code = get_code
    health, active = _probe_ethereum(config, ctx)
    assert active is None and health.status == "degraded"
    assert health.detail == "Contract bytecode missing for AccessPayment on active RPC"
    assert seen == [health.contracts["ImageRegistry"], health.contracts["AccessPayment"]]

    ctx.w3.eth.chain_id = 1
    seen.clear()
    health, active = _probe_ethereum(config, ctx)
    assert active is None and health.actual_chain_id == 1 and not seen
    assert health.detail == "Connected RPC chainId does not match expected network"

    data = json.loads(raw)
    data["deploymentId"] = DEP_MAIN
    manifest_file.write_text(json.dumps(data), encoding="utf-8")
    assert ApiConfig.from_env(env, load_dotenv=False).deployment_id == DEP_MAIN
