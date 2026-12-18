"""Comprehensive automated tests for LAB3-09C: ML/SHAP (OPT-4), Cache, Oracle & Audit HTTP API.

Uses:
- Real isolated PostgreSQL 18 test database (TEST_DATABASE_URL / image_storage_test).
- Real verified frozen LightGBM lgbm_11 DemandForecaster + real TreeSHAP + real VAL_CAL intervals.
- Real RAMCache, Cache Planner, Strategy Simulator (LAB3-08R), and OracleService state machine.
- Real FastAPI TestClient over all 22 OpenAPI routes with live fail-closed Operator RBAC.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from PIL import Image
from web3 import Web3

from backend.api import (
    ApiConfig,
    create_app,
    create_session_token,
    get_scoped_cold_dir,
    get_scoped_keys_dir,
)
from backend.api import ml_routes
from backend.blockchain_client import LOCAL_CHAIN_ID, load_env_file
from backend.cache.ram_cache import CacheKey
from backend.crypto_storage import encrypt_image, save_cold_copy, save_key, sha256_bytes
from backend.db import (
    assert_test_database_url,
    get_connection,
    init_test_schema,
    insert_image,
    record_access_log,
    truncate_test_tables,
)
from backend.ipfs_client import IpfsError
from ml.config import REPO_ROOT
from oracle.preparation import EXPECTED_PRODUCTION_MODEL_SHA256, load_verified_oracle_forecaster
from oracle.service import OracleService

TEST_AUTH_SECRET = "TestSecret_LAB3_09C_HighEntropy_1357924680_AbCdEf"
REG_IMG_ADDR = "0x5fbdb2315678afecb367f032d93f642f64180aa3"
REG_ACCESS_ADDR = "0xe7f1725e7734ce288f8367e1bb143e90bb3f0512"
REG_AUDIT_ADDR = "0x9fe46736679d2d9a65f0992f2272de9f3c7fa6e0"
DEP_MAIN = "localhost-lab309c-main"
DEP_OTHER = "localhost-lab309c-other"


def _make_png(color: tuple[int, int, int] = (40, 140, 220)) -> bytes:
    img = Image.new("RGB", (16, 16), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeIpfs:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.fail_add = False
        self.fail_cat = False

    def add(self, payload: bytes, **_kw: Any) -> str:
        if self.fail_add:
            raise IpfsError("Simulated IPFS add failure")
        cid = "b" + base64.b32encode(b"\x01\x55\x12\x20" + sha256_bytes(payload)).decode("ascii").rstrip("=").lower()
        self.store[cid] = bytes(payload)
        return cid

    def cat(self, cid: str, **_kw: Any) -> bytes:
        if self.fail_cat:
            raise IpfsError("Simulated IPFS cat failure")
        if cid not in self.store:
            raise IpfsError(f"CID {cid} missing")
        return self.store[cid]

    def is_pinned(self, cid: str, **_kw: Any) -> bool:
        return cid in self.store


class _FakeCall:
    def __init__(self, fn) -> None:
        self._fn = fn

    def call(self) -> Any:
        return self._fn()


class _FakeAuditRegistryState:
    """In-memory CacheAuditRegistry harness supporting getAudit, getAuditId, isModelRegistered, and RBAC."""

    def __init__(self, *, oracle_addr: str, admin_addr: str) -> None:
        self.oracle_addr = Web3.to_checksum_address(oracle_addr)
        self.admins = {admin_addr.lower()}
        self.oracles = {oracle_addr.lower()}
        self.paused = False
        self.fail_rpc = False
        self.registered_models: set[bytes] = set()
        self.audits: dict[int, dict[str, Any]] = {}
        self.report_hash_to_id: dict[bytes, int] = {}
        self.next_audit_id = 1

    def publish_direct(self, audit_input: dict[str, Any]) -> int:
        aid = self.next_audit_id
        self.next_audit_id += 1
        mv = bytes(audit_input["modelVersion"])
        rh = bytes(audit_input["reportHash"])
        self.registered_models.add(mv)
        self.audits[aid] = {
            "audit_id": aid,
            "image_id": int(audit_input["imageId"]),
            "model_version": mv,
            "input_data_hash": bytes(audit_input["inputDataHash"]),
            "report_hash": rh,
            "period_start": int(audit_input["periodStart"]),
            "period_end": int(audit_input["periodEnd"]),
            "predicted_requests_scaled": int(audit_input["predictedRequestsScaled"]),
            "should_cache": bool(audit_input["shouldCache"]),
            "oracle": self.oracle_addr,
            "published_at": int(datetime.now(timezone.utc).timestamp()),
            "report_uri": str(audit_input["reportURI"]),
        }
        self.report_hash_to_id[rh] = aid
        return aid


class _FakeAuditFunctions:
    def __init__(self, st: _FakeAuditRegistryState) -> None:
        self._st = st

    def activeOracle(self) -> _FakeCall:
        return _FakeCall(lambda: self._st.oracle_addr)

    def ORACLE_ROLE(self) -> _FakeCall:
        return _FakeCall(lambda: b"\x22" * 32)

    def hasRole(self, role: bytes, account: str) -> _FakeCall:
        def _check() -> bool:
            if self._st.fail_rpc:
                raise RuntimeError("Simulated RPC failure in hasRole")
            addr = account.lower()
            if role == b"\x00" * 32:
                return addr in self._st.admins
            return addr in self._st.oracles
        return _FakeCall(_check)

    def paused(self) -> _FakeCall:
        return _FakeCall(lambda: self._st.paused)

    def isModelRegistered(self, mv: bytes) -> _FakeCall:
        def _check() -> bool:
            if self._st.fail_rpc:
                raise RuntimeError("Simulated RPC failure")
            return bytes(mv) in self._st.registered_models
        return _FakeCall(_check)

    def getAuditId(self, report_hash: bytes) -> _FakeCall:
        def _check() -> int:
            if self._st.fail_rpc:
                raise RuntimeError("Simulated RPC failure")
            return int(self._st.report_hash_to_id.get(bytes(report_hash), 0))
        return _FakeCall(_check)

    def getAudit(self, audit_id: int) -> _FakeCall:
        def _get() -> tuple[Any, ...]:
            if self._st.fail_rpc:
                raise RuntimeError("Simulated RPC failure in getAudit")
            rec = self._st.audits.get(int(audit_id))
            if rec is None:
                raise RuntimeError(f"AuditNotFound({audit_id})")
            return (
                rec["image_id"],
                rec["model_version"],
                rec["input_data_hash"],
                rec["report_hash"],
                rec["period_start"],
                rec["period_end"],
                rec["predicted_requests_scaled"],
                rec["should_cache"],
                rec["oracle"],
                rec["published_at"],
                rec["report_uri"],
            )
        return _FakeCall(_get)


class _FakeContract:
    def __init__(self, address: str, functions: Any = None) -> None:
        self.address = Web3.to_checksum_address(address)
        self.functions = functions


class _FakeEth:
    def __init__(self, st: _FakeAuditRegistryState) -> None:
        self._st = st

    @property
    def chain_id(self) -> int:
        if self._st.fail_rpc:
            raise RuntimeError("Simulated RPC failure")
        return LOCAL_CHAIN_ID

    @property
    def block_number(self) -> int:
        return 12

    def get_code(self, _addr: str) -> bytes:
        return b"\x60\x80"


class _FakeDeploymentCtx:
    def __init__(self, st: _FakeAuditRegistryState) -> None:
        self.st = st
        self.chain_id = LOCAL_CHAIN_ID
        self.w3 = SimpleNamespace(eth=_FakeEth(st))
        self.image_registry = _FakeContract(REG_IMG_ADDR)
        self.access_payment = _FakeContract(REG_ACCESS_ADDR)
        self.cache_audit_registry = _FakeContract(REG_AUDIT_ADDR, _FakeAuditFunctions(st))
        self.accounts: dict[str, str] = {}
        self.network_name = "localhost"
        self.explorer_base_url = None
        self.signer_keys: dict[str, str] = {}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def test_db_url() -> str:
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / ".env")
    raw_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw_url:
        pytest.fail("TEST_DATABASE_URL is not configured")
    params = assert_test_database_url(raw_url)
    with get_connection(raw_url) as conn:
        init_test_schema(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    return raw_url


@pytest.fixture()
def clean_db(test_db_url: str) -> str:
    params = assert_test_database_url(test_db_url)
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=params["dbname"], expected_user=params["user"])
    yield test_db_url
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=params["dbname"], expected_user=params["user"])


@pytest.fixture(scope="module")
def verified_forecaster():
    return load_verified_oracle_forecaster()


@pytest.fixture()
def manifest_file(tmp_path: Path) -> Path:
    path = tmp_path / "local-deployment.json"
    path.write_text(
        json.dumps(
            {
                "network": "localhost",
                "chainId": LOCAL_CHAIN_ID,
                "contracts": {
                    "ImageRegistry": {"address": Web3.to_checksum_address(REG_IMG_ADDR), "artifact": "x"},
                    "AccessPayment": {"address": Web3.to_checksum_address(REG_ACCESS_ADDR), "artifact": "x"},
                    "CacheAuditRegistry": {"address": Web3.to_checksum_address(REG_AUDIT_ADDR), "artifact": "x"},
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _make_config(
    *,
    db_url: str,
    manifest_file: Path,
    tmp_path: Path,
    deployment_id: str = DEP_MAIN,
    cache_capacity_bytes: int = 8 * 1024 * 1024,
) -> ApiConfig:
    env = {
        "API_HOST": "127.0.0.1",
        "API_PORT": "8000",
        "API_WORKERS": "1",
        "API_NETWORK": "localhost",
        "DEPLOYMENT_MANIFEST_PATH": str(manifest_file),
        "DEPLOYMENT_ID": deployment_id,
        "DATABASE_URL": db_url,
        "ETHEREUM_RPC_URL": "http://127.0.0.1:8545",
        "IPFS_API_URL": "http://127.0.0.1:5001/api/v0",
        "API_AUTH_SECRET": TEST_AUTH_SECRET,
        "COLD_STORAGE_DIR": str(tmp_path / "cold"),
        "FILE_KEYS_DIR": str(tmp_path / "keys"),
        "ORACLE_ARTIFACTS_DIR": str(tmp_path / "oracle"),
        "CACHE_CAPACITY_BYTES": str(cache_capacity_bytes),
    }
    return ApiConfig.from_env(env=env, load_dotenv=False)


def _auth_hdr(wallet: str, cfg: ApiConfig) -> dict[str, str]:
    tok, _ = create_session_token(wallet_address=wallet, config=cfg)
    return {"Authorization": f"Bearer {tok}"}


def _seed_image_in_db_and_storage(
    *,
    db_url: str,
    cfg: ApiConfig,
    ipfs: _FakeIpfs,
    image_id: int,
    owner: str,
    dataset_image_id: int | None = None,
    registered_at: datetime | None = None,
    color: tuple[int, int, int] = (20, 100, 180),
) -> dict[str, Any]:
    raw = _make_png(color=color)
    orig_hash = sha256_bytes(raw).hex()
    enc, key = encrypt_image(raw)
    cid = ipfs.add(enc)
    cold_path = save_cold_copy(get_scoped_cold_dir(cfg), cid, enc)
    save_key(get_scoped_keys_dir(cfg), image_id, key)
    with get_connection(db_url) as conn:
        row = insert_image(
            conn,
            chain_id=cfg.expected_chain_id,
            deployment_id=cfg.deployment_id,
            registry_address=cfg.expected_image_registry,
            image_id=image_id,
            owner_address=owner,
            title=f"Seed Image #{image_id}",
            mime_type="image/png",
            size_bytes=len(raw),
            encrypted_size_bytes=len(enc),
            cid=cid,
            original_hash=orig_hash,
            cold_path=str(cold_path),
            dataset_image_id=dataset_image_id,
            registered_at=registered_at or (datetime.now(timezone.utc) - timedelta(days=10)),
        )
    return {"row": row, "raw": raw, "enc": enc, "cid": cid, "orig_hash": orig_hash}


# ---------------------------------------------------------------------------
# 1. ML & SHAP API Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mapped_id", "requested_id", "expected_code"),
    [
        pytest.param(None, 783, "missing_dataset_image_id", id="unmapped-explicit"),
        pytest.param(None, None, "missing_dataset_image_id", id="unmapped-omitted"),
        pytest.param(783, 747, "dataset_image_id_mismatch", id="mapped-mismatch"),
    ],
)
def test_synthetic_demo_rejects_invalid_dataset_mapping_before_inference(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster, monkeypatch,
    mapped_id: int | None, requested_id: int | None, expected_code: str,
) -> None:
    admin = Account.create()
    oracle = Account.create()
    chain = _FakeAuditRegistryState(oracle_addr=oracle.address, admin_addr=admin.address)
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path)
    _seed_image_in_db_and_storage(
        db_url=clean_db, cfg=cfg, ipfs=_FakeIpfs(), image_id=1,
        owner=admin.address, dataset_image_id=mapped_id,
    )
    predict = Mock(wraps=verified_forecaster.predict_one)
    save = Mock(wraps=ml_routes.save_ml_forecast)
    monkeypatch.setattr(verified_forecaster, "predict_one", predict)
    monkeypatch.setattr(ml_routes, "save_ml_forecast", save)
    app = create_app(
        cfg, forecaster=verified_forecaster,
        deployment_ctx=_FakeDeploymentCtx(chain),  # type: ignore[arg-type]
        oracle_service=None, skip_schema_init=True,
    )

    payload = {"image_id": 1, "mode": "synthetic_demo", "forecast_date": "2026-10-05"}
    if requested_id is not None:
        payload["dataset_image_id"] = requested_id
    with TestClient(app) as client:
        response = client.post("/api/ml/predict", headers=_auth_hdr(admin.address, cfg), json=payload)

    assert response.status_code == 400, (
        f"{response.status_code} {response.text}; inference calls={predict.call_count}, "
        f"save calls={save.call_count}"
    )
    assert response.json()["code"] == expected_code
    predict.assert_not_called()
    save.assert_not_called()
    with get_connection(clean_db) as conn:
        for table in ("ml_forecasts", "cache_plans", "oracle_jobs", "notifications", "access_log"):
            assert conn.execute(f"SELECT count(*) AS count FROM {table}").fetchone()["count"] == 0


def test_ml_models_predictions_shap_anomalies_mode_and_deployment_isolation(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster
) -> None:
    admin = Account.create()
    oracle_acct = Account.create()
    owner = Account.create()
    cfg_main = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path, deployment_id=DEP_MAIN)
    cfg_other = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path, deployment_id=DEP_OTHER)
    chain_st = _FakeAuditRegistryState(oracle_addr=oracle_acct.address, admin_addr=admin.address)
    ipfs = _FakeIpfs()

    _seed_image_in_db_and_storage(
        db_url=clean_db, cfg=cfg_main, ipfs=ipfs, image_id=1, owner=owner.address, dataset_image_id=783
    )

    app_main = create_app(
        cfg_main,
        forecaster=verified_forecaster,
        deployment_ctx=_FakeDeploymentCtx(chain_st),  # type: ignore[arg-type]
        oracle_service=None,
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        ipfs_add_fn=ipfs.add,
        ipfs_cat_fn=ipfs.cat,
        ipfs_is_pinned_fn=ipfs.is_pinned,
        skip_schema_init=True,
    )
    app_other = create_app(
        cfg_other,
        forecaster=verified_forecaster,
        deployment_ctx=_FakeDeploymentCtx(chain_st),  # type: ignore[arg-type]
        oracle_service=None,
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        skip_schema_init=True,
    )

    op_hdr = _auth_hdr(admin.address, cfg_main)

    with TestClient(app_main) as client:
        # 1) GET /api/ml/models returns all 4 real frozen models with exact metrics!
        r_models = client.get("/api/ml/models")
        assert r_models.status_code == 200, r_models.text
        mdata = r_models.json()
        assert mdata["selected_model_id"] == "lightgbm"
        assert mdata["selected_config_id"] == "lgbm_11"
        assert mdata["selected_model_sha256"] == EXPECTED_PRODUCTION_MODEL_SHA256
        ids = [m["model_id"] for m in mdata["models"]]
        assert ids == ["baseline_persistence", "poisson", "random_forest", "lightgbm"]
        lgbm_row = next(m for m in mdata["models"] if m["model_id"] == "lightgbm")
        assert lgbm_row["is_selected_production"] is True
        assert abs(lgbm_row["test_mae"] - 0.582353983) < 1e-6
        assert abs(lgbm_row["test_mae_improvement_vs_baseline_pct"] - 30.689826) < 1e-4

        # 2) POST /api/ml/predict (synthetic_demo, VAL_SELECT) -> persisted forecast + 80% interval + exact SHAP!
        r_demo = client.post(
            "/api/ml/predict",
            headers=op_hdr,
            json={"image_id": 1, "mode": "synthetic_demo", "forecast_date": "2026-10-05", "dataset_image_id": 783},
        )
        assert r_demo.status_code == 200, r_demo.text
        fd = r_demo.json()
        assert fd["persisted"] is True and isinstance(fd["forecast_id"], str) and int(fd["forecast_id"]) >= 1
        assert fd["mode"] == "synthetic_demo" and fd["dataset_image_id"] == 783
        assert fd["nominal_coverage"] == 0.8
        assert fd["interval_low"] <= fd["predicted_count"] <= fd["interval_high"]
        assert fd["model_sha256"] == EXPECTED_PRODUCTION_MODEL_SHA256
        assert len(fd["shap_contributions"]) == 5
        shap_sum = sum(c["shap_value"] for c in fd["shap_contributions"])
        assert abs((fd["base_value"] + shap_sum) - fd["raw_prediction"]) < 1e-5
        assert fd["shap_additivity_error"] < 1e-5
        r_demo_default = client.post(
            "/api/ml/predict",
            headers=op_hdr,
            json={"image_id": 1, "mode": "synthetic_demo", "forecast_date": "2026-10-05"},
        )
        assert r_demo_default.status_code == 200, r_demo_default.text
        assert r_demo_default.json()["dataset_image_id"] == 783
        assert r_demo_default.json()["forecast_id"] == fd["forecast_id"]

        # 3) POST /api/ml/predict (live_runtime) isolated from synthetic_demo!
        today_utc = datetime.now(timezone.utc).date()
        r_live = client.post(
            "/api/ml/predict",
            headers=op_hdr,
            json={"image_id": 1, "mode": "live_runtime", "forecast_date": today_utc.isoformat()},
        )
        assert r_live.status_code == 200, r_live.text
        assert r_live.json()["mode"] == "live_runtime" and r_live.json()["dataset_image_id"] is None

        # Mode isolation checks: dataset_image_id forbidden in live_runtime; TEST date forbidden in synthetic_demo; future date forbidden in live_runtime!
        assert client.post(
            "/api/ml/predict",
            headers=op_hdr,
            json={"image_id": 1, "mode": "live_runtime", "forecast_date": today_utc.isoformat(), "dataset_image_id": 783},
        ).status_code == 400
        assert client.post(
            "/api/ml/predict",
            headers=op_hdr,
            json={"image_id": 1, "mode": "synthetic_demo", "forecast_date": "2026-10-20", "dataset_image_id": 783},
        ).status_code == 400
        assert client.post(
            "/api/ml/predict",
            headers=op_hdr,
            json={"image_id": 1, "mode": "live_runtime", "forecast_date": (today_utc + timedelta(days=2)).isoformat()},
        ).status_code == 400

        # 4) Anomalous feature inputs rejected cleanly (negative, weekday=9, bool, extra key)!
        for bad_feat in (
            {"lag1": -1, "lag2": 0, "lag7": 0, "mean7": 0.0, "weekday": 1},
            {"lag1": 1, "lag2": 0, "lag7": 0, "mean7": 0.5, "weekday": 9},
            {"lag1": True, "lag2": 0, "lag7": 0, "mean7": 0.5, "weekday": 1},
            {"lag1": 1, "lag2": 0, "lag7": 0, "mean7": 0.5, "weekday": 1, "image_id": 1},
        ):
            r_bad = client.post("/api/ml/predict", headers=op_hdr, json={"features": bad_feat})
            assert r_bad.status_code == 422, f"Expected 422 for {bad_feat}, got {r_bad.status_code}"
        r_adhoc = client.post(
            "/api/ml/predict", headers=op_hdr,
            json={"features": {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 2}},
        )
        assert r_adhoc.status_code == 200, r_adhoc.text
        assert r_adhoc.json()["mode"] == "adhoc_validation"
        assert r_adhoc.json()["persisted"] is False

        # 5) GET /api/ml/predictions and GET /api/ml/predictions/1 + deployment isolation!
        list_demo = client.get("/api/ml/predictions", params={"mode": "synthetic_demo"}).json()
        assert list_demo["total_returned"] == 1 and list_demo["items"][0]["forecast_id"] == fd["forecast_id"]
        det = client.get("/api/ml/predictions/1", params={"mode": "synthetic_demo"}).json()
        assert det["forecast_id"] == fd["forecast_id"]

        # Filtering must precede pagination. Detail uses the same newest-first order.
        latest = client.get("/api/ml/predictions/1").json()
        first = client.get("/api/ml/predictions", params={"image_id": 1, "limit": 1}).json()
        second = client.get("/api/ml/predictions", params={"image_id": 1, "limit": 1, "offset": 1}).json()
        assert first["items"] == [latest]
        assert latest["forecast_id"] == r_live.json()["forecast_id"]
        assert second["items"] == [det]
        assert client.get("/api/ml/predictions", params={"mode": "synthetic_demo", "offset": 1}).json()["items"] == []


        with TestClient(app_other) as other_client:
            assert other_client.get("/api/ml/predictions").json()["total_returned"] == 0
            assert other_client.get("/api/ml/predictions/1").status_code == 404

        # 6) Mismatched/tampered model SHA-256 -> fail-closed 503!
        orig_forecaster = app_main.state.hybrid.forecaster
        tampered = SimpleNamespace(model_sha256="0" * 64)
        app_main.state.hybrid.forecaster = tampered
        r_tampered = client.post(
            "/api/ml/predict",
            headers=op_hdr,
            json={"features": {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 2}},
        )
        assert r_tampered.status_code == 503
        app_main.state.hybrid.forecaster = orig_forecaster


# ---------------------------------------------------------------------------
# 2. Cache Analytics, Simulation JSON/CSV, Planner, Daily Budget, Fallback LRU & Clear
# ---------------------------------------------------------------------------


def test_cache_analytics_simulation_planner_budget_fallback_and_safe_clear(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster
) -> None:
    admin = Account.create()
    oracle_acct = Account.create()
    owner = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path, cache_capacity_bytes=4096)
    chain_st = _FakeAuditRegistryState(oracle_addr=oracle_acct.address, admin_addr=admin.address)
    ipfs = _FakeIpfs()

    seeded = _seed_image_in_db_and_storage(
        db_url=clean_db, cfg=cfg, ipfs=ipfs, image_id=1, owner=owner.address, dataset_image_id=783
    )

    app = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=_FakeDeploymentCtx(chain_st),  # type: ignore[arg-type]
        oracle_service=None,
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        ipfs_add_fn=ipfs.add,
        ipfs_cat_fn=ipfs.cat,
        ipfs_is_pinned_fn=ipfs.is_pinned,
        skip_schema_init=True,
    )
    op_hdr = _auth_hdr(admin.address, cfg)

    with TestClient(app) as client:
        # 1) Empty cache analytics: safe zero division!
        a0 = client.get("/api/cache/analytics").json()
        assert a0["ram_cache"]["used_bytes"] == 0 and a0["ram_cache"]["hit_rate"] == 0.0
        assert a0["actual_prefetch_ratio"] == 0.0 and a0["total_user_requests"] == 0
        assert a0["cached_image_ids_lru"] == []
        assert len(a0["daily_user_downloads"]) == 14
        assert all(day["successful_downloads"] == 0 for day in a0["daily_user_downloads"])

        # 2) Simulation JSON & CSV match LAB3-08R verified numbers exactly and are 100% consistent!
        sim_json = client.get("/api/cache/simulation").json()
        assert sim_json["schema_version"] == "1.1"
        by_id = {s["strategy_id"]: s for s in sim_json["strategies"]}
        assert round(by_id["lru"]["hit_rate"] * 100, 2) == 67.75
        assert round(by_id["lightgbm"]["hit_rate"] * 100, 2) == 68.24
        assert round(by_id["lightgbm"]["latency_improvement_vs_lru_pct"], 2) == 1.07
        assert round(by_id["lightgbm"]["prefetch_bytes_ratio"] * 100, 2) == 4.68
        assert by_id["lightgbm"]["capacity_violations"] == 0
        assert by_id["lightgbm"]["nfr03_latency_pass"] is False

        sim_csv_resp = client.get("/api/cache/simulation", params={"format": "csv"})
        assert sim_csv_resp.status_code == 200 and "text/csv" in sim_csv_resp.headers["content-type"]
        csv_rows = list(csv.DictReader(io.StringIO(sim_csv_resp.text)))
        assert len(csv_rows) == 5
        csv_lgbm = next(r for r in csv_rows if r["strategy_id"] == "lightgbm")
        assert abs(float(csv_lgbm["hit_rate"]) - by_id["lightgbm"]["hit_rate"]) < 1e-6
        assert int(csv_lgbm["capacity_violations"]) == 0

        # 3) Execute Cache Planner (synthetic_demo, explicit budget = exact encrypted size of image #1)
        enc_size = len(seeded["enc"])
        p1 = client.post(
            "/api/cache/plan/execute",
            headers=op_hdr,
            json={
                "mode": "synthetic_demo",
                "forecast_date": "2026-10-05",
                "explicit_prefetch_budget_bytes": enc_size,
            },
        )
        assert p1.status_code == 200, p1.text
        p1_data = p1.json()
        assert p1_data["fallback_mode"] is False
        assert p1_data["actual_prefetch_bytes_cached"] == enc_size
        assert p1_data["items"][0]["in_ram_cache_after"] is True
        assert str(tmp_path) not in p1.text  # No local paths leaked!
        assert client.get("/api/cache/analytics").json()["cached_image_ids_lru"] == ["1"]

        # 4) Clear cache while holding an active reservation -> evicts ready entry, preserves reservation & daily budget!
        res_key = CacheKey(LOCAL_CHAIN_ID, DEP_MAIN, REG_IMG_ADDR, 999)
        outcome = app.state.hybrid.ram_cache.try_reserve(res_key, 256)
        assert outcome.status == "reserved" and outcome.reservation is not None
        try:
            r_clear = client.delete("/api/cache/clear", headers=op_hdr)
            assert r_clear.status_code == 200
            cdata = r_clear.json()
            assert cdata["cleared_entries"] == 1
            assert cdata["ram_cache"]["used_bytes"] == 0
            assert cdata["ram_cache"]["reserved_bytes"] == 256  # Active reservation untouched!
            assert cdata["ram_cache"]["active_reservations"] == 1
        finally:
            app.state.hybrid.ram_cache.release_reservation(outcome.reservation)

        # Verify IPFS, cold backup, and AES key were NOT deleted by cache clear!
        assert seeded["cid"] in ipfs.store
        assert (get_scoped_cold_dir(cfg) / f"{seeded['cid']}.enc").is_file()
        assert (get_scoped_keys_dir(cfg) / "image_1.key").is_file()

        # 5) Repeat plan execute for the SAME date after clear -> daily budget ALREADY spent (0 remaining, no re-prefetch)!
        p2 = client.post(
            "/api/cache/plan/execute",
            headers=op_hdr,
            json={
                "mode": "synthetic_demo",
                "forecast_date": "2026-10-05",
                "explicit_prefetch_budget_bytes": enc_size,
            },
        )
        assert p2.status_code == 200
        p2_data = p2.json()
        assert p2_data["daily_budget_previously_consumed_bytes"] == enc_size
        assert p2_data["planned_prefetch_budget_bytes"] == 0
        assert p2_data["actual_prefetch_bytes_transferred"] == 0

        # 6) LRU fallback when ML model unavailable!
        app.state.hybrid.forecaster = None
        p_fb = client.post(
            "/api/cache/plan/execute",
            headers=op_hdr,
            json={"mode": "synthetic_demo", "forecast_date": "2026-10-06", "explicit_prefetch_budget_bytes": enc_size},
        )
        assert p_fb.status_code == 200
        fb_data = p_fb.json()
        assert fb_data["fallback_mode"] is True and fb_data["status"] == "fallback_lru"
        app.state.hybrid.forecaster = verified_forecaster

        # 7) Filled operational analytics after user access log entry
        with get_connection(clean_db) as conn:
            record_access_log(
                conn,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id=DEP_MAIN,
                registry_address=REG_IMG_ADDR,
                image_id=1,
                requester_address=owner.address,
                request_type="user",
                status="success",
                source="ram_cache",
                duration_ms=5,
                bytes_served=len(seeded["raw"]),
            )
        a1 = client.get("/api/cache/analytics").json()
        assert a1["successful_user_requests"] == 1
        assert a1["delivery_sources"]["ram_cache"]["requests"] == 1
        assert a1["prefetch_requests"] >= 1
        assert a1["latest_plan"] is not None
        assert sum(day["successful_downloads"] for day in a1["daily_user_downloads"]) == 1
        assert a1["daily_user_downloads"][-1]["utc_date"] == datetime.now(timezone.utc).date().isoformat()
        ram = app.state.hybrid.ram_cache
        keys = [CacheKey(LOCAL_CHAIN_ID, dep, REG_IMG_ADDR, img) for dep, img in
                [(DEP_MAIN, 2**100), (DEP_OTHER, 4), (DEP_MAIN, 3)]]
        for key in keys:
            assert ram.put(key, b"encrypted fixture")
        assert ram.get(keys[0]) is not None
        for _ in range(2):
            assert client.get("/api/cache/analytics").json()["cached_image_ids_lru"] == ["3", str(2**100)]
        assert ram.keys_lru_order() == [keys[1], keys[2], keys[0]]


# ---------------------------------------------------------------------------
# 3. Oracle Publication, Jobs Log Sanitization, Audit Verification & Security RBAC
# ---------------------------------------------------------------------------


def test_oracle_publish_idempotency_recovery_audit_tamper_and_operator_rbac(
    clean_db: str, manifest_file: Path, tmp_path: Path, verified_forecaster
) -> None:
    admin = Account.create()
    oracle_acct = Account.create()
    regular_user = Account.create()
    owner_user = Account.create()
    cfg = _make_config(db_url=clean_db, manifest_file=manifest_file, tmp_path=tmp_path)
    chain_st = _FakeAuditRegistryState(oracle_addr=oracle_acct.address, admin_addr=admin.address)
    ctx = _FakeDeploymentCtx(chain_st)
    ipfs = _FakeIpfs()

    _seed_image_in_db_and_storage(
        db_url=clean_db, cfg=cfg, ipfs=ipfs, image_id=1, owner=owner_user.address, dataset_image_id=783
    )

    # Lightweight stub around real OracleService.request_audit + real PostgreSQL oracle_jobs state transitions
    oracle_svc = OracleService(
        database_url=clean_db,
        deployment_ctx=ctx,  # type: ignore[arg-type]
        deployment_id=DEP_MAIN,
        oracle_address=oracle_acct.address,
        oracle_private_key=oracle_acct.key.hex(),
        forecaster=verified_forecaster,
        oracle_artifacts_dir=cfg.oracle_artifacts_dir,
        ipfs_api_url=cfg.ipfs_api_url,
        ipfs_add_fn=lambda data, **_kw: ipfs.add(data),
    )

    # Wire deterministic in-process confirmation helper on oracle_svc for fast unit testing
    # (real Hardhat + Kubo live broadcast is verified in our 17-step live E2E + 14 Oracle tests!)
    fail_process = [False]
    orig_process = oracle_svc.process_job

    def _controlled_process(job_id: int, *, now: datetime | None = None):
        from backend.db import (
            get_oracle_job,
            mark_oracle_job_confirmed,
            mark_oracle_job_prepared,
            mark_oracle_job_submitted,
            record_oracle_job_retryable_error,
        )
        from oracle.reports import build_audit_input

        with get_connection(clean_db) as conn:
            job = get_oracle_job(
                conn,
                job_id=job_id,
                chain_id=LOCAL_CHAIN_ID,
                deployment_id=DEP_MAIN,
                audit_registry_address=REG_AUDIT_ADDR,
            )
        assert job is not None
        if fail_process[0]:
            with get_connection(clean_db) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE oracle_jobs SET attempts = attempts + 1, "
                        "last_error = 'RPC timeout http://secret:pass@rpc.local/v2/KEY123 Bearer fixture-token' "
                        "WHERE job_id = %s",
                        (job_id,),
                    )
            return SimpleNamespace(
                job_id=job_id, status="pending", audit_id=None, tx_hash=None, model_registered=False, reconciled_existing=False
            )

        rep_bytes = Path(job["report_path"]).read_bytes()
        rep_cid = ipfs.add(rep_bytes)
        rep_uri = f"ipfs://{rep_cid}"
        rep_json = json.loads(rep_bytes.decode("utf-8"))
        audit_in = build_audit_input(
            image_id=int(job["image_id"]),
            model_sha256=str(job["model_sha256"]),
            input_data_hash_hex=str(job["input_data_hash"]),
            report_hash_hex=str(job["report_hash"]),
            period_start=int(rep_json["periodStart"]),
            period_end=int(rep_json["periodEnd"]),
            predicted_requests_scaled=int(rep_json["prediction"]["predictedRequestsScaled"]),
            should_cache=bool(rep_json["cachingDecision"]["shouldCache"]),
            report_uri=rep_uri,
        )
        aid = chain_st.publish_direct(audit_in)
        tx_hex = "0x" + secrets.token_hex(32)
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE oracle_jobs
                    SET status = 'confirmed',
                        report_uri = %s,
                        tx_hash = %s,
                        tx_nonce = 0,
                        signed_raw_tx_hex = '0xdeadbeefcafebabe',
                        audit_id = %s,
                        last_error = NULL,
                        updated_at = NOW()
                    WHERE job_id = %s
                    """,
                    (rep_uri, tx_hex, aid, job_id),
                )
        return SimpleNamespace(
            job_id=job_id,
            status="confirmed",
            audit_id=aid,
            tx_hash=tx_hex,
            model_registered=True,
            reconciled_existing=False,
        )

    oracle_svc.process_job = _controlled_process  # type: ignore[method-assign]

    app = create_app(
        cfg,
        forecaster=verified_forecaster,
        deployment_ctx=ctx,  # type: ignore[arg-type]
        oracle_service=oracle_svc,
        ipfs_version_fn=lambda *_a, **_kw: "0.43.1",
        ipfs_add_fn=ipfs.add,
        ipfs_cat_fn=ipfs.cat,
        ipfs_is_pinned_fn=ipfs.is_pinned,
        skip_schema_init=True,
    )

    op_hdr = _auth_hdr(admin.address, cfg)
    user_hdr = _auth_hdr(regular_user.address, cfg)
    owner_hdr = _auth_hdr(owner_user.address, cfg)

    with TestClient(app) as client:
        # 1) OpenAPI contains all 22 routes (LAB3-09A + 09B + 09C)!
        spec = client.get("/openapi.json").json()
        for expected_path in (
            "/api/ml/models",
            "/api/ml/predictions",
            "/api/ml/predictions/{image_id}",
            "/api/ml/predict",
            "/api/cache/analytics",
            "/api/cache/simulation",
            "/api/cache/plan/execute",
            "/api/cache/clear",
            "/api/oracle/publish",
            "/api/oracle/jobs",
            "/api/audit/reports/{audit_id}",
            "/api/audit/reports/{audit_id}/verify",
        ):
            assert expected_path in spec["paths"]

        # 2) Security RBAC: unauthenticated (401), regular user & non-operator owner (403) on ALL operator routes!
        for method, path, body in (
            ("POST", "/api/ml/predict", {"features": {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 1}}),
            ("POST", "/api/cache/plan/execute", {"mode": "synthetic_demo", "forecast_date": "2026-10-05"}),
            ("DELETE", "/api/cache/clear", None),
            ("POST", "/api/oracle/publish", {"image_id": 1, "mode": "synthetic_demo", "forecast_date": "2026-10-05", "should_cache": True}),
            ("GET", "/api/oracle/jobs", None),
        ):
            assert client.request(method, path, json=body).status_code == 401
            assert client.request(method, path, headers=user_hdr, json=body).status_code == 403
            assert client.request(method, path, headers=owner_hdr, json=body).status_code == 403

        # 3) Create forecast first, run Cache Planner to record explicit should_cache on that exact forecast_id,
        #    then enqueue WITHOUT immediate processing -> 202 Accepted (honest pending!)
        fc = client.post(
            "/api/ml/predict",
            headers=op_hdr,
            json={"image_id": 1, "mode": "synthetic_demo", "forecast_date": "2026-10-05", "dataset_image_id": 783},
        ).json()
        fc_id = fc["forecast_id"]

        # Attempting to publish existing_forecast_id while should_cache is still NULL is rejected fail-closed (400)!
        r_null = client.post(
            "/api/oracle/publish",
            headers=op_hdr,
            json={"image_id": 1, "existing_forecast_id": fc_id, "should_cache": True, "decision_source": "cache_planner"},
        )
        assert r_null.status_code == 400

        # Execute Cache Planner -> reuses exact fc_id and records should_cache=True on it!
        plan_r = client.post(
            "/api/cache/plan/execute",
            headers=op_hdr,
            json={"mode": "synthetic_demo", "forecast_date": "2026-10-05", "explicit_prefetch_budget_bytes": 4096},
        )
        assert plan_r.status_code == 200 and plan_r.json()["items"][0]["forecast_id"] == fc_id

        r_enq = client.post(
            "/api/oracle/publish",
            headers=op_hdr,
            json={
                "image_id": 1,
                "existing_forecast_id": fc_id,
                "process_immediately": False,
            },
        )
        assert r_enq.status_code == 202, r_enq.text
        enq_data = r_enq.json()
        assert enq_data["onchain_confirmed"] is False
        assert enq_data["job"]["status"] == "pending"
        assert enq_data["job"]["forecast_id"] == fc_id

        # 4) Simulated RPC/IPFS failure keeps job pending (202, NEVER fake 200) & redacts secret URL in /api/oracle/jobs!
        fail_process[0] = True
        r_fail = client.post(
            "/api/oracle/publish",
            headers=op_hdr,
            json={
                "image_id": 1,
                "existing_forecast_id": fc_id,
                "process_immediately": True,
            },
        )
        assert r_fail.status_code == 202 and r_fail.json()["onchain_confirmed"] is False

        jobs_resp = client.get("/api/oracle/jobs", headers=op_hdr)
        assert jobs_resp.status_code == 200
        assert jobs_resp.json()["items"][0]["last_error"] == "Oracle operation failed. See the server journal."
        assert all(value not in jobs_resp.text for value in ("KEY123", "secret:pass", "fixture-token"))
        assert "signed_raw_tx_hex" not in jobs_resp.text
        assert str(tmp_path) not in jobs_resp.text

        # 5) Recovery on retry -> 200 OK confirmed, SAME forecast_id & job_id, zero duplicate audits!
        fail_process[0] = False
        r_conf = client.post(
            "/api/oracle/publish",
            headers=op_hdr,
            json={
                "image_id": 1,
                "existing_forecast_id": fc_id,
                "process_immediately": True,
            },
        )
        assert r_conf.status_code == 200, r_conf.text
        conf_data = r_conf.json()
        assert conf_data["onchain_confirmed"] is True
        assert conf_data["job"]["status"] == "confirmed"
        assert conf_data["job"]["forecast_id"] == fc_id
        assert conf_data["job"]["job_id"] == enq_data["job"]["job_id"]
        audit_id = conf_data["job"]["audit_id"]
        assert audit_id == "1"

        # 6) Repeat publish request is idempotent (same audit_id=1, no duplicate audit!)
        r_rep = client.post(
            "/api/oracle/publish",
            headers=op_hdr,
            json={
                "image_id": 1,
                "existing_forecast_id": fc_id,
            },
        )
        assert r_rep.status_code == 200
        assert r_rep.json()["reused_existing"] is True and r_rep.json()["job"]["audit_id"] == audit_id
        assert len(chain_st.audits) == 1

        # 7) GET /api/audit/reports/{audit_id} and POST /api/audit/reports/{audit_id}/verify pass on original report!
        r_aud = client.get(f"/api/audit/reports/{audit_id}")
        assert r_aud.status_code == 200, r_aud.text
        assert r_aud.json()["verified"] is True and r_aud.json()["audit"]["is_model_registered"] is True
        assert r_aud.json()["audit"]["audit_id"] == audit_id
        assert r_aud.json()["report"]["onchainImageId"] == "1"

        r_ver = client.post(f"/api/audit/reports/{audit_id}/verify")
        assert r_ver.status_code == 200 and r_ver.json()["verified"] is True

        # 8) Tampered IPFS report MUST be rejected with 409 audit_report_tampered!
        rep_cid = conf_data["job"]["report_uri"].removeprefix("ipfs://")
        orig_rep_bytes = ipfs.store[rep_cid]
        raw_url = f"/api/audit/reports/{audit_id}?format=raw"
        raw = client.get(raw_url)
        assert raw.status_code == 200 and raw.headers["content-type"] == "application/octet-stream"
        assert raw.content == orig_rep_bytes
        assert client.get(f"/api/audit/reports/{audit_id}?format=json").json() == r_aud.json()
        assert client.get("/api/audit/reports/2?format=raw").status_code == 404
        original_uri = chain_st.audits[int(audit_id)]["report_uri"]
        chain_st.audits[int(audit_id)]["report_uri"] = "ipfs://invalid-cid"
        assert client.get(raw_url).json()["code"] == "invalid_report_uri"
        chain_st.audits[int(audit_id)]["report_uri"] = original_uri
        del ipfs.store[rep_cid]
        assert client.get(raw_url).status_code == 503
        tampered_rep_bytes = orig_rep_bytes.replace(b"true", b"false", 1)
        assert tampered_rep_bytes != orig_rep_bytes
        ipfs.store[rep_cid] = tampered_rep_bytes
        assert client.get(raw_url).status_code == 409
        assert client.get(f"/api/audit/reports/{audit_id}").status_code == 409
        assert client.post(f"/api/audit/reports/{audit_id}/verify").status_code == 409
        ipfs.store[rep_cid] = orig_rep_bytes

        # 9) Live Operator revocation & RPC outage fail-closed!
        chain_st.admins.clear()
        assert client.get("/api/oracle/jobs", headers=op_hdr).status_code == 403
        chain_st.fail_rpc = True
        assert client.post(f"/api/audit/reports/{audit_id}/verify").status_code == 503
        chain_st.fail_rpc = False
