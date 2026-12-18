"""Real PostgreSQL 18 integration tests for backend/db (LAB3-06 / LAB3-06R).

Runs exclusively against an isolated test database specified by TEST_DATABASE_URL,
protected by both static libpq parameter validation (assert_test_database_url),
runtime current_database() verification (assert_connected_to_test_database),
TRUNCATE without CASCADE, and dedicated PostgreSQL role isolation.
Never uses SQLite or mocked SQL queries.
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from backend.blockchain_client import load_env_file
from backend.db import (
    UINT64_MAX,
    UINT256_MAX,
    DatabaseConnectionError,
    QueryValidationError,
    StateTransitionError,
    UnsafeTestDatabaseError,
    assert_connected_to_test_database,
    assert_test_database_url,
    begin_confirm_pending_upload,
    build_live_ml_features,
    check_database_health,
    claim_next_oracle_job,
    claim_oracle_job_by_id,
    compute_oracle_idempotency_key,
    create_auth_nonce,
    create_pending_upload,
    enqueue_oracle_job,
    extract_database_name,
    finalize_pending_upload_and_upsert_image,
    get_auth_nonce,
    get_chain_sync_state,
    get_connection,
    get_completed_user_served_bytes,
    get_daily_user_demand,
    get_image,
    get_latest_cache_plan,
    get_ml_forecast,
    get_oracle_job,
    get_pending_upload,
    init_schema,
    init_test_schema,
    insert_image,
    insert_notification,
    list_cache_plans,
    list_images,
    list_ml_forecasts,
    list_notifications,
    list_recoverable_pending_uploads,
    list_recoverable_submitted_oracle_jobs,
    mark_all_notifications_read,
    mark_notification_read,
    mark_oracle_job_confirmed,
    mark_oracle_job_prepared,
    mark_oracle_job_submitted,
    mark_oracle_job_terminal,
    mark_pending_upload_status,
    record_access_log,
    record_oracle_job_retryable_error,
    redeem_auth_nonce,
    redact_database_url,
    requeue_paused_oracle_jobs,
    save_cache_plan,
    save_ml_forecast,
    truncate_test_tables,
    update_ml_forecast_should_cache,
    upsert_chain_sync_state,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

EXPECTED_TABLES = (
    "access_log",
    "auth_nonces",
    "cache_plans",
    "chain_sync_state",
    "images",
    "ml_forecasts",
    "notifications",
    "oracle_jobs",
    "pending_uploads",
)

CHAIN_LOCAL = 31337
CHAIN_SEPOLIA = 11155111
DEP_A = "hardhat-reset-2026-11-29-a"
DEP_B = "hardhat-reset-2026-11-29-b"
DEP_SEP = "sepolia-v1"

REG_ADDR_1 = "0x5FbDB2315678afecb367f032d93F642f64180aa3"
REG_ADDR_2 = "0x95cD111F76Fe1F61c5ECCb7b6c24770eCc29d6De"
AUDIT_ADDR_1 = "0x9fE46736679d2D9a65F0992F2272dE9f3c7fa6e0"
ACCESS_ADDR_1 = "0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512"

OWNER_1 = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
USER_1 = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"
USER_2 = "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC"

HASH_ORIG = "a" * 64
HASH_MODEL = "d63a60414b0cea5ca2d82f23e13b227db1650fff9e90baefd6f2ddd6f8d07abc"
HASH_MODEL_ALT = "d36c972b8a8c693a7a7beb77ab453d54c9ee3c50c6dff195651b5f16e3b61ac3"
HASH_INPUT = "b" * 64
HASH_REPORT = "c" * 64
TX_HASH_1 = "0x" + "1" * 64
TX_HASH_2 = "0x" + "2" * 64
TX_HASH_3 = "0x" + "3" * 64
SIGNED_RAW_TX = "0x02f86b827a6901843b9aca00847735940082520894" + "4" * 40
SIGNED_RAW_TX_BUMP = "0x02f86b827a6901847735940084b2d05e0082520894" + "5" * 40


def _resolve_test_db_url() -> str:
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / "runtime" / "pg_local.env")
    if not os.environ.get("TEST_DATABASE_URL"):
        load_env_file(REPO_ROOT / ".env")
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail(
            "TEST_DATABASE_URL is not set. Start local PostgreSQL 18 and configure TEST_DATABASE_URL."
        )
    assert_test_database_url(url)
    return url


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = _resolve_test_db_url()
    params = assert_test_database_url(url)
    expected_db = params["dbname"]
    expected_user = params["user"]
    with get_connection(url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT version() AS server_version")
            ver = str(cur.fetchone()["server_version"])
        assert "PostgreSQL 18" in ver
        # Verify current_database() and dedicated test role BEFORE init_schema on the SAME connection.
        init_test_schema(conn, expected_db_name=expected_db, expected_user=expected_user)
    return url


@pytest.fixture()
def clean_db(test_db_url: str) -> str:
    params = assert_test_database_url(test_db_url)
    expected_db = params["dbname"]
    expected_user = params["user"]
    with get_connection(test_db_url) as conn:
        truncate_test_tables(conn, expected_db_name=expected_db, expected_user=expected_user)
    return test_db_url


def _seed_image(
    conn: psycopg.Connection,
    *,
    chain_id: int = CHAIN_LOCAL,
    deployment_id: str = DEP_A,
    registry_address: str = REG_ADDR_1,
    image_id: int = 1,
    owner_address: str = OWNER_1,
    registered_at: datetime | None = None,
    dataset_image_id: int | None = None,
) -> dict:
    return insert_image(
        conn,
        chain_id=chain_id,
        deployment_id=deployment_id,
        registry_address=registry_address,
        image_id=image_id,
        owner_address=owner_address,
        title=f"Image #{image_id}",
        mime_type="image/png",
        size_bytes=4096,
        encrypted_size_bytes=4129,
        cid=f"bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbz{image_id % 10}",
        original_hash=HASH_ORIG,
        cold_path=f"runtime/cold/{chain_id}/{deployment_id}/image_{image_id}.enc",
        dataset_image_id=dataset_image_id,
        registered_at=registered_at or datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc),
    )


def _sample_forecast_kwargs(
    *,
    chain_id: int = CHAIN_LOCAL,
    deployment_id: str = DEP_A,
    registry_address: str = REG_ADDR_1,
    image_id: int = 1,
    mode: str = "live_runtime",
    feature_source: str = "live_runtime",
    dataset_image_id: int | None = None,
    forecast_date: date = date(2026, 10, 10),
    model_sha256: str = HASH_MODEL,
) -> dict:
    start_utc = datetime(forecast_date.year, forecast_date.month, forecast_date.day, tzinfo=timezone.utc)
    end_utc = start_utc + timedelta(days=1)
    return {
        "chain_id": chain_id,
        "deployment_id": deployment_id,
        "registry_address": registry_address,
        "image_id": image_id,
        "model_sha256": model_sha256,
        "forecast_date": forecast_date,
        "period_start": start_utc,
        "period_end": end_utc,
        "mode": mode,
        "feature_source": feature_source,
        "dataset_image_id": dataset_image_id,
        "features": {"lag1": 12, "lag2": 9, "lag7": 14, "mean7": 11.428571429, "weekday": forecast_date.weekday()},
        "raw_prediction": 13.36970768474754,
        "predicted_count": 13.36970768474754,
        "interval_low": 4.949962791780758,
        "interval_high": 21.78945257771432,
        "nominal_coverage": 0.80,
        "clipped_to_zero": False,
        "shap_values": [
            {"feature": "lag1", "value": 12, "shap_value": 0.8680906833798737},
            {"feature": "lag2", "value": 9, "shap_value": -0.11972385833384194},
            {"feature": "lag7", "value": 14, "shap_value": 0.7309263279476002},
            {"feature": "mean7", "value": 11.428571429, "shap_value": 10.560617412525028},
            {"feature": "weekday", "value": forecast_date.weekday(), "shap_value": 0.46135794495528815},
        ],
        "base_value": 0.8684391742735624,
    }


def _negative_clipped_forecast_kwargs(
    *,
    chain_id: int = CHAIN_LOCAL,
    deployment_id: str = DEP_A,
    registry_address: str = REG_ADDR_1,
    image_id: int = 1,
    mode: str = "synthetic_demo",
    feature_source: str = "synthetic_demo_dataset",
    dataset_image_id: int | None = 783,
) -> dict:
    """Mathematically self-consistent negative raw forecast clipped to zero."""
    return {
        "chain_id": chain_id,
        "deployment_id": deployment_id,
        "registry_address": registry_address,
        "image_id": image_id,
        "model_sha256": HASH_MODEL,
        "forecast_date": date(2026, 10, 10),
        "period_start": datetime(2026, 10, 10, 0, 0, tzinfo=timezone.utc),
        "period_end": datetime(2026, 10, 11, 0, 0, tzinfo=timezone.utc),
        "mode": mode,
        "feature_source": feature_source,
        "dataset_image_id": dataset_image_id,
        "features": {"lag1": 0, "lag2": 0, "lag7": 0, "mean7": 0.0, "weekday": 5},
        "raw_prediction": -0.123456,
        "predicted_count": 0.0,
        "interval_low": 0.0,
        "interval_high": 0.5,
        "nominal_coverage": 0.80,
        "clipped_to_zero": True,
        "shap_values": [
            {"feature": "lag1", "value": 0, "shap_value": -0.15},
            {"feature": "lag2", "value": 0, "shap_value": -0.05},
            {"feature": "lag7", "value": 0, "shap_value": -0.05},
            {"feature": "mean7", "value": 0.0, "shap_value": -0.10},
            {"feature": "weekday", "value": 5, "shap_value": -0.023456},
        ],
        "base_value": 0.25,
    }


def test_schema_init_idempotent_preserves_data_and_exact_nine_tables(clean_db: str) -> None:
    with get_connection(clean_db) as conn:
        _seed_image(conn, image_id=1)

    init_schema(clean_db)
    init_schema(clean_db)

    with get_connection(clean_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
                ORDER BY table_name
                """
            )
            tables = tuple(row["table_name"] for row in cur.fetchall())
        assert tables == EXPECTED_TABLES
        assert len(tables) == 9
        img = get_image(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=1,
        )
        assert img is not None
        assert img["title"] == "Image #1"


def test_connection_security_query_override_redaction_and_role_isolation(clean_db: str) -> None:
    # 1) Password redaction across URI authority, query params, invalid port, and libpq conninfo.
    for raw_dsn, secret in (
        ("postgresql://image_app:AUTH_SECRET_1@127.0.0.1:5433/image_storage_test", "AUTH_SECRET_1"),
        ("postgresql://image_app@127.0.0.1:5433/image_storage_test?password=QUERY_SECRET_2&sslmode=disable", "QUERY_SECRET_2"),
        ("postgresql://image_app:BADPORT_SECRET_3@127.0.0.1:notaport/image_storage_test?password=Q3", "BADPORT_SECRET_3"),
        ("host=127.0.0.1 port=5433 dbname=image_storage_test user=u password=KV_SECRET_4", "KV_SECRET_4"),
    ):
        masked = redact_database_url(raw_dsn)
        assert secret not in masked
        assert "***" in masked

    # Unreachable connection error never leaks query or authority passwords.
    bad_dsn = "postgresql://image_app:LEAK_CHECK_99@127.0.0.1:1/image_storage_test?password=LEAK_Q_99"
    with pytest.raises(DatabaseConnectionError) as exc_info:
        with get_connection(bad_dsn, connect_timeout=1):
            pass
    assert "LEAK_CHECK_99" not in str(exc_info.value)
    assert "LEAK_Q_99" not in str(exc_info.value)

    # 2) Bypass attempts against assert_test_database_url must ALL fail closed (including working role fallback).
    bypass_urls = [
        "postgresql://user_test:password@localhost:5433/image_storage_test?dbname=image_storage",
        "postgresql://user_test:password@localhost:5433/image_storage_test?host=127.0.0.1",
        "postgresql://user_test:password@localhost:5433/image_storage_test?port=5432",
        "postgresql://user_test:password@localhost:5433/image_storage_test?service=prod",
        "postgresql://user_test:password@localhost:5433/image_storage",
        "postgresql://user_test:password@localhost:5433/postgres",
        "postgresql://image_app:password@localhost:5433/image_storage_test",
        "postgresql://postgres:password@localhost:5433/image_storage_test",
        "host=localhost port=5433 dbname=image_storage user=image_app password=pw",
    ]
    for bad_test_url in bypass_urls:
        with pytest.raises(UnsafeTestDatabaseError):
            assert_test_database_url(bad_test_url)

    # Loopback alias collision (localhost vs 127.0.0.1 vs ::1) and same working role must be rejected.
    with pytest.raises(UnsafeTestDatabaseError):
        assert_test_database_url(
            "postgresql://u_test:p@localhost:5433/custom_test",
            working_database_url="postgresql://u:p@127.0.0.1:5433/custom_test",
        )
    with pytest.raises(UnsafeTestDatabaseError):
        assert_test_database_url(
            "postgresql://u_test:p@[::1]:5433/custom_test",
            working_database_url="postgresql://u:p@127.0.0.1:5433/custom_test",
        )
    with pytest.raises(UnsafeTestDatabaseError):
        assert_test_database_url(
            "postgresql://shared_test:p@127.0.0.1:5433/other_test",
            working_database_url="postgresql://shared_test:p@127.0.0.1:5433/work_db",
        )

    # 3) Runtime current_database() and current_user guard rejects mismatched DB or role.
    with get_connection(clean_db) as conn:
        with pytest.raises(UnsafeTestDatabaseError):
            assert_connected_to_test_database(conn, expected_db_name="other_test")
        with pytest.raises(UnsafeTestDatabaseError):
            assert_connected_to_test_database(conn, expected_db_name="image_storage_test", expected_user="wrong_test")

    # 4) Dedicated test role (image_app_test) is isolated from working database (image_storage).
    parsed = urlsplit(clean_db)
    if (parsed.username or "").lower() == "image_app_test":
        work_probe_url = urlunsplit((parsed.scheme, parsed.netloc, "/image_storage", "", ""))
        with pytest.raises(DatabaseConnectionError):
            with get_connection(work_probe_url, connect_timeout=2):
                pass


def test_constraints_pk_fk_unique_check_and_uint256_roundtrip(clean_db: str) -> None:
    huge_image_id = UINT256_MAX
    huge_audit_id = (1 << 200) + 123456789
    huge_block = UINT64_MAX

    with get_connection(clean_db) as conn:
        img = _seed_image(conn, image_id=huge_image_id)
        assert img["image_id"] == huge_image_id

        forecast = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=huge_image_id))
        enqueued = enqueue_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            forecast_id=forecast["forecast_id"],
            image_id=huge_image_id,
            model_sha256=HASH_MODEL,
            input_data_hash=HASH_INPUT,
        )
        claimed = claim_next_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-uint256",
        )
        assert claimed is not None
        job_id = claimed["job_id"]
        token = claimed["lease_token"]
        assert job_id == enqueued["job"]["job_id"]

        mark_oracle_job_prepared(
            conn,
            job_id=job_id,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-uint256",
            lease_token=token,
            report_hash=HASH_REPORT,
            input_path="runtime/oracle/in.json",
            report_path="runtime/oracle/out.json",
            report_uri="ipfs://bafybeireport1",
        )
        submitted = mark_oracle_job_submitted(
            conn,
            job_id=job_id,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-uint256",
            lease_token=token,
            tx_hash=TX_HASH_1,
            tx_nonce=UINT64_MAX,
            signed_raw_tx_hex=SIGNED_RAW_TX,
        )
        assert submitted["tx_nonce"] == UINT64_MAX
        confirmed = mark_oracle_job_confirmed(
            conn,
            job_id=job_id,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-uint256",
            lease_token=token,
            audit_id=huge_audit_id,
            tx_hash=TX_HASH_1,
        )
        assert confirmed["audit_id"] == huge_audit_id

        sync = upsert_chain_sync_state(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            contract_address=REG_ADDR_1,
            last_synced_block=huge_block,
        )
        assert sync["last_synced_block"] == huge_block

    with get_connection(clean_db) as conn:
        with pytest.raises(QueryValidationError):
            _seed_image(conn, image_id=UINT256_MAX + 1)
        with pytest.raises(QueryValidationError):
            _seed_image(conn, image_id=0)
        with pytest.raises(QueryValidationError):
            _seed_image(conn, image_id=True)  # type: ignore[arg-type]

    with pytest.raises(psycopg.errors.UniqueViolation):
        with get_connection(clean_db) as conn:
            _seed_image(conn, image_id=huge_image_id)

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with get_connection(clean_db) as conn:
            record_access_log(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=9999,
                request_type="user",
                status="success",
                source="ram_cache",
                duration_ms=5,
                bytes_served=4096,
            )

    with pytest.raises(psycopg.errors.CheckViolation):
        with get_connection(clean_db) as conn:
            record_access_log(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=huge_image_id,
                request_type="user",
                status="denied",
                source="ram_cache",
                duration_ms=2,
                bytes_served=100,
            )


def test_sql_forecast_integrity_nan_inf_bounds_dataset_fk_and_model_hash_fk(clean_db: str) -> None:
    """Direct SQL and Python integrity checks for NaN/Inf, period bounds, clipping, SHAP, dataset_image_id, and model_sha256 FK."""
    with get_connection(clean_db) as conn:
        _seed_image(conn, image_id=1, dataset_image_id=783)
        valid_fc = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=1))

    # 1) Direct raw SQL INSERTs with NaN, +Infinity, -Infinity MUST fail PostgreSQL CHECK!
    base_sql = """
        INSERT INTO ml_forecasts (
            chain_id, deployment_id, registry_address, image_id, model_sha256,
            forecast_date, period_start, period_end, mode, feature_source,
            dataset_image_id, features_json, raw_prediction, predicted_count,
            interval_low, interval_high, nominal_coverage, clipped_to_zero,
            shap_values_json, base_value
        )
        VALUES (
            31337, %s, %s, 1, %s,
            DATE '2026-10-10',
            TIMESTAMPTZ '2026-10-10 00:00:00+00',
            TIMESTAMPTZ '2026-10-11 00:00:00+00',
            'live_runtime', 'live_runtime', NULL,
            '{"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 5}'::jsonb,
            %s::double precision, %s::double precision,
            %s::double precision, %s::double precision,
            %s::double precision, FALSE,
            '[{"feature":"lag1"},{"feature":"lag2"},{"feature":"lag7"},{"feature":"mean7"},{"feature":"weekday"}]'::jsonb,
            %s::double precision
        )
    """
    bad_float_vectors = [
        ("NaN", "NaN", "0.0", "1.0", "0.8", "0.0"),
        ("Infinity", "Infinity", "0.0", "Infinity", "0.8", "0.0"),
        ("-Infinity", "0.0", "0.0", "1.0", "0.8", "0.0"),
        ("1.0", "1.0", "NaN", "2.0", "0.8", "0.0"),
        ("1.0", "1.0", "0.0", "NaN", "0.8", "0.0"),
        ("1.0", "1.0", "0.0", "2.0", "NaN", "0.0"),
        ("1.0", "1.0", "0.0", "2.0", "0.8", "NaN"),
        ("1.0", "1.0", "0.0", "2.0", "0.8", "Infinity"),
        # predicted_count != raw_prediction when clipped_to_zero = FALSE
        ("5.0", "4.0", "0.0", "10.0", "0.8", "0.0"),
        # interval does not contain predicted_count
        ("5.0", "5.0", "6.0", "10.0", "0.8", "0.0"),
    ]
    for raw_p, pred_p, low_p, high_p, cov_p, base_p in bad_float_vectors:
        with pytest.raises(psycopg.errors.CheckViolation):
            with get_connection(clean_db) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        base_sql,
                        (DEP_A, REG_ADDR_1.lower(), HASH_MODEL, raw_p, pred_p, low_p, high_p, cov_p, base_p),
                    )

    # 2) Direct SQL period_start mismatch relative to forecast_date fails CHECK.
    with pytest.raises(psycopg.errors.CheckViolation):
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO ml_forecasts (
                        chain_id, deployment_id, registry_address, image_id, model_sha256,
                        forecast_date, period_start, period_end, mode, feature_source,
                        dataset_image_id, features_json, raw_prediction, predicted_count,
                        interval_low, interval_high, nominal_coverage, clipped_to_zero,
                        shap_values_json, base_value
                    )
                    VALUES (
                        31337, %s, %s, 1, %s,
                        DATE '2026-10-10',
                        TIMESTAMPTZ '2026-10-10 01:00:00+00',
                        TIMESTAMPTZ '2026-10-11 01:00:00+00',
                        'live_runtime', 'live_runtime', NULL,
                        '{"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 5}'::jsonb,
                        1.0, 1.0, 0.0, 2.0, 0.8, FALSE,
                        '[{"feature":"lag1"},{"feature":"lag2"},{"feature":"lag7"},{"feature":"mean7"},{"feature":"weekday"}]'::jsonb,
                        0.0
                    )
                    """,
                    (DEP_A, REG_ADDR_1.lower(), HASH_MODEL),
                )

    # 3) Python validation rejects invalid features (reusing ml.inference), bad SHAP additivity, bad interval.
    with get_connection(clean_db) as conn:
        bad_feat = _sample_forecast_kwargs(image_id=1)
        bad_feat["features"] = {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1 + 2j, "weekday": 5}
        with pytest.raises(QueryValidationError):
            save_ml_forecast(conn, **bad_feat)

        bad_weekday = _sample_forecast_kwargs(image_id=1)
        bad_weekday["features"] = {"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 7}
        with pytest.raises(QueryValidationError):
            save_ml_forecast(conn, **bad_weekday)

        bad_shap = _sample_forecast_kwargs(image_id=1)
        bad_shap["base_value"] = 999.0
        with pytest.raises(QueryValidationError, match="SHAP additivity"):
            save_ml_forecast(conn, **bad_shap)

        bad_interval = _negative_clipped_forecast_kwargs(image_id=1)
        bad_interval["interval_low"] = 4.95
        with pytest.raises(QueryValidationError, match="interval_low <= predicted_count"):
            save_ml_forecast(conn, **bad_interval)

    # 4) Catalog dataset_image_id mismatch on synthetic_demo fails SQL FK (image 1 has dataset_image_id=783).
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with get_connection(clean_db) as conn:
            save_ml_forecast(
                conn,
                **_negative_clipped_forecast_kwargs(image_id=1, dataset_image_id=784),
            )

    # 5) oracle_jobs model_sha256 mismatch vs ml_forecasts fails BOTH Python validation AND direct SQL FK.
    with get_connection(clean_db) as conn:
        with pytest.raises(QueryValidationError, match="does not match"):
            enqueue_oracle_job(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                forecast_id=valid_fc["forecast_id"],
                image_id=1,
                model_sha256=HASH_MODEL_ALT,
                input_data_hash=HASH_INPUT,
            )
        # Forged idempotency_key is rejected.
        with pytest.raises(QueryValidationError, match="canonical SHA-256"):
            enqueue_oracle_job(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                idempotency_key="f" * 64,
                forecast_id=valid_fc["forecast_id"],
                image_id=1,
                model_sha256=HASH_MODEL,
                input_data_hash=HASH_INPUT,
            )

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO oracle_jobs (
                        chain_id, deployment_id, audit_registry_address, idempotency_key,
                        forecast_id, image_id, model_sha256, input_data_hash
                    )
                    VALUES (31337, %s, %s, %s, %s, 1, %s, %s)
                    """,
                    (DEP_A, AUDIT_ADDR_1.lower(), "e" * 64, valid_fc["forecast_id"], HASH_MODEL_ALT, HASH_INPUT),
                )


def test_network_and_hardhat_reset_deployment_isolation(clean_db: str) -> None:
    now_utc = datetime(2026, 10, 10, 0, 5, tzinfo=timezone.utc)
    with get_connection(clean_db) as conn:
        _seed_image(conn, chain_id=CHAIN_LOCAL, deployment_id=DEP_A, registry_address=REG_ADDR_1, image_id=1)
        _seed_image(conn, chain_id=CHAIN_LOCAL, deployment_id=DEP_B, registry_address=REG_ADDR_1, image_id=1)
        _seed_image(conn, chain_id=CHAIN_LOCAL, deployment_id=DEP_A, registry_address=REG_ADDR_2, image_id=1)
        _seed_image(conn, chain_id=CHAIN_SEPOLIA, deployment_id=DEP_SEP, registry_address=REG_ADDR_2, image_id=1)

        record_access_log(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=1,
            request_type="user",
            status="success",
            source="ipfs",
            duration_ms=25,
            bytes_served=4096,
            timestamp=datetime(2026, 10, 9, 10, 0, tzinfo=timezone.utc),
        )

    with get_connection(clean_db) as conn:
        assert len(list_images(conn, chain_id=CHAIN_LOCAL, deployment_id=DEP_A, registry_address=REG_ADDR_1)) == 1
        assert len(list_images(conn, chain_id=CHAIN_LOCAL, deployment_id=DEP_B, registry_address=REG_ADDR_1)) == 1
        assert len(list_images(conn, chain_id=CHAIN_SEPOLIA, deployment_id=DEP_SEP, registry_address=REG_ADDR_2)) == 1

        feat_a = build_live_ml_features(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=1,
            forecast_date=date(2026, 10, 10),
            now=now_utc,
        )
        feat_b = build_live_ml_features(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_B,
            registry_address=REG_ADDR_1,
            image_id=1,
            forecast_date=date(2026, 10, 10),
            now=now_utc,
        )
        assert feat_a["features"]["lag1"] == 1
        assert feat_b["features"]["lag1"] == 0


def test_auth_nonce_single_use_expiry_wrong_wallet_and_concurrency(clean_db: str) -> None:
    now = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
    valid_nonce = "nonce_valid_0123456789abcdef"
    expired_nonce = "nonce_expired_0123456789abcd"
    race_nonce = "nonce_race_0123456789abcdef0"

    with get_connection(clean_db) as conn:
        create_auth_nonce(
            conn,
            nonce=valid_nonce,
            wallet_address=USER_1,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            created_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        create_auth_nonce(
            conn,
            nonce=expired_nonce,
            wallet_address=USER_1,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            created_at=now - timedelta(minutes=10),
            expires_at=now - timedelta(minutes=5),
        )
        create_auth_nonce(
            conn,
            nonce=race_nonce,
            wallet_address=USER_1,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            created_at=now,
            expires_at=now + timedelta(minutes=5),
        )

    with get_connection(clean_db) as conn:
        assert (
            redeem_auth_nonce(
                conn,
                nonce=valid_nonce,
                wallet_address=USER_2,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                now=now + timedelta(seconds=10),
            )
            is None
        )
        assert (
            redeem_auth_nonce(
                conn,
                nonce=valid_nonce,
                wallet_address=USER_1,
                chain_id=CHAIN_SEPOLIA,
                deployment_id=DEP_A,
                now=now + timedelta(seconds=10),
            )
            is None
        )
        assert (
            redeem_auth_nonce(
                conn,
                nonce=expired_nonce,
                wallet_address=USER_1,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                now=now,
            )
            is None
        )

        redeemed = redeem_auth_nonce(
            conn,
            nonce=valid_nonce,
            wallet_address=USER_1.upper().replace("0X", "0x"),
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            now=now + timedelta(seconds=10),
        )
        assert redeemed is not None and redeemed["used_at"] is not None
        assert (
            redeem_auth_nonce(
                conn,
                nonce=valid_nonce,
                wallet_address=USER_1,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                now=now + timedelta(seconds=11),
            )
            is None
        )
        stored = get_auth_nonce(conn, nonce=valid_nonce)
        assert stored is not None and stored["used_at"] is not None

    workers = 12
    barrier = threading.Barrier(workers)

    def _attempt(_idx: int) -> bool:
        with get_connection(clean_db) as thread_conn:
            barrier.wait()
            row = redeem_auth_nonce(
                thread_conn,
                nonce=race_nonce,
                wallet_address=USER_1,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                now=now + timedelta(seconds=30),
            )
            return row is not None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_attempt, range(workers)))
    assert results.count(True) == 1
    assert results.count(False) == workers - 1


def test_pending_upload_two_phase_confirm_recovery_and_replay_protection(clean_db: str) -> None:
    now = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
    with get_connection(clean_db) as conn:
        create_pending_upload(
            conn,
            upload_id="upload_0001_alpha",
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            owner_address=OWNER_1,
            title="Sunset Photo",
            mime_type="image/jpeg",
            size_bytes=8192,
            encrypted_size_bytes=8225,
            cid="bafybeisunset001",
            original_hash=HASH_ORIG,
            cold_path="runtime/cold/sunset.enc",
            staging_key_path="runtime/keys/staging/upload_0001_alpha.key",
            created_at=now,
            expires_at=now + timedelta(minutes=30),
        )
        create_pending_upload(
            conn,
            upload_id="upload_0002_beta",
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            owner_address=OWNER_1,
            title="Duplicate TX Attempt",
            mime_type="image/png",
            size_bytes=1024,
            encrypted_size_bytes=1057,
            cid="bafybeidup002",
            original_hash="e" * 64,
            cold_path="runtime/cold/dup.enc",
            staging_key_path="runtime/keys/staging/upload_0002_beta.key",
            created_at=now,
            expires_at=now + timedelta(minutes=30),
        )

    with get_connection(clean_db) as conn:
        step1 = begin_confirm_pending_upload(
            conn,
            upload_id="upload_0001_alpha",
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            owner_address=OWNER_1,
            confirmed_image_id=7,
            confirmed_tx_hash=TX_HASH_1,
            now=now + timedelta(minutes=1),
        )
        assert step1["state"] == "claimed_for_confirmation"
        assert step1["upload"]["status"] == "confirming"
        assert step1["upload"]["confirmed_at"] is None

    with get_connection(clean_db) as conn:
        recoverable = list_recoverable_pending_uploads(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            now=now + timedelta(minutes=2),
        )
        assert [u["upload_id"] for u in recoverable] == ["upload_0001_alpha"]
        assert (
            get_image(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=7,
            )
            is None
        )

        retry1 = begin_confirm_pending_upload(
            conn,
            upload_id="upload_0001_alpha",
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            owner_address=OWNER_1,
            confirmed_image_id=7,
            confirmed_tx_hash=TX_HASH_1,
            now=now + timedelta(minutes=2),
        )
        assert retry1["state"] == "already_confirming"

        finalized = finalize_pending_upload_and_upsert_image(
            conn,
            upload_id="upload_0001_alpha",
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            owner_address=OWNER_1,
            confirmed_image_id=7,
            confirmed_tx_hash=TX_HASH_1,
            confirmed_at=now + timedelta(minutes=3),
        )
        assert finalized["upload"]["status"] == "confirmed"
        assert finalized["image"]["image_id"] == 7

        finalized_again = finalize_pending_upload_and_upsert_image(
            conn,
            upload_id="upload_0001_alpha",
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            owner_address=OWNER_1,
            confirmed_image_id=7,
            confirmed_tx_hash=TX_HASH_1,
            confirmed_at=now + timedelta(minutes=4),
        )
        assert finalized_again["upload"]["status"] == "confirmed"

        with pytest.raises(StateTransitionError):
            begin_confirm_pending_upload(
                conn,
                upload_id="upload_0001_alpha",
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                owner_address=OWNER_1,
                confirmed_image_id=7,
                confirmed_tx_hash=TX_HASH_2,
            )

    with pytest.raises(psycopg.errors.UniqueViolation):
        with get_connection(clean_db) as conn:
            begin_confirm_pending_upload(
                conn,
                upload_id="upload_0002_beta",
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                owner_address=OWNER_1,
                confirmed_image_id=8,
                confirmed_tx_hash=TX_HASH_1,
            )

    with get_connection(clean_db) as conn:
        cancelled = mark_pending_upload_status(
            conn,
            upload_id="upload_0002_beta",
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            target_status="cancelled",
            now=now + timedelta(minutes=5),
        )
        assert cancelled is not None and cancelled["status"] == "cancelled"
        fetched = get_pending_upload(
            conn,
            upload_id="upload_0002_beta",
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
        )
        assert fetched is not None and fetched["status"] == "cancelled"


def test_access_log_utc_boundaries_midday_registration_incomplete_day_and_cold_start(clean_db: str) -> None:
    forecast_d = date(2026, 10, 10)  # Saturday -> weekday == 5
    valid_now = datetime(2026, 10, 10, 0, 5, tzinfo=timezone.utc)
    premature_now = datetime(2026, 10, 9, 23, 59, 59, tzinfo=timezone.utc)

    with get_connection(clean_db) as conn:
        # Image 1: exact midnight registration on d-7 (2026-10-03 00:00:00Z) -> full 7 observed days.
        _seed_image(conn, image_id=1, registered_at=datetime(2026, 10, 3, 0, 0, 0, tzinfo=timezone.utc))
        # Image 2: registered earlier with ZERO accesses -> true zero demand (NOT cold-start).
        _seed_image(conn, image_id=2, registered_at=datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc))
        # Image 3: registered MID-DAY on d-7 (2026-10-03 14:30:00Z) -> 2026-10-03 is partial, NOT full day -> 6 days -> cold-start!
        _seed_image(conn, image_id=3, registered_at=datetime(2026, 10, 3, 14, 30, 0, tzinfo=timezone.utc))
        # Image 4: registered on forecast day 2026-10-10 00:05Z -> 0 observed days -> cold-start.
        _seed_image(conn, image_id=4, registered_at=datetime(2026, 10, 10, 0, 5, 0, tzinfo=timezone.utc))

        # Valid user/success accesses for Image 1:
        # d-7 = 2026-10-03: 3 accesses
        for sec in (0, 10, 59):
            record_access_log(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=1,
                requester_address=USER_1,
                request_type="user",
                status="success",
                source="ipfs",
                duration_ms=20,
                bytes_served=4096,
                timestamp=datetime(2026, 10, 3, 0, 0, sec, tzinfo=timezone.utc),
            )
        # d-2 = 2026-10-08: 2 accesses
        for hour in (1, 23):
            record_access_log(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=1,
                requester_address=USER_1,
                request_type="user",
                status="success",
                source="ram_cache",
                duration_ms=2,
                bytes_served=4096,
                timestamp=datetime(2026, 10, 8, hour, 59, 59, tzinfo=timezone.utc),
            )
        # d-1 = 2026-10-09: 4 accesses including 23:59:59Z
        for ts in (
            datetime(2026, 10, 9, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 9, 12, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 9, 23, 30, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 9, 23, 59, 59, tzinfo=timezone.utc),
        ):
            record_access_log(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=1,
                requester_address=USER_1,
                request_type="user",
                status="success",
                source="cold_storage",
                duration_ms=45,
                bytes_served=4096,
                timestamp=ts,
            )

        # Noise events that MUST BE EXCLUDED (denied, error, prefetch, current day d, day d-8):
        record_access_log(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=1,
            requester_address=USER_2,
            request_type="user",
            status="denied",
            source="none",
            duration_ms=1,
            bytes_served=0,
            timestamp=datetime(2026, 10, 9, 15, 0, tzinfo=timezone.utc),
        )
        record_access_log(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=1,
            requester_address=USER_1,
            request_type="user",
            status="error",
            source="ipfs",
            duration_ms=150,
            bytes_served=0,
            timestamp=datetime(2026, 10, 9, 16, 0, tzinfo=timezone.utc),
        )
        record_access_log(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=1,
            requester_address=None,
            request_type="prefetch",
            status="success",
            source="ipfs",
            duration_ms=30,
            bytes_served=4129,
            timestamp=datetime(2026, 10, 9, 17, 0, tzinfo=timezone.utc),
        )
        record_access_log(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=1,
            requester_address=USER_1,
            request_type="user",
            status="success",
            source="ram_cache",
            duration_ms=1,
            bytes_served=4096,
            timestamp=datetime(2026, 10, 10, 0, 0, 0, tzinfo=timezone.utc),
        )
        record_access_log(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=1,
            requester_address=USER_1,
            request_type="user",
            status="success",
            source="ram_cache",
            duration_ms=1,
            bytes_served=4096,
            timestamp=datetime(2026, 10, 2, 23, 59, 59, tzinfo=timezone.utc),
        )

        # Access on partial registration day for Image 3 (2026-10-03 18:00Z) + full day 2026-10-09
        record_access_log(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=3,
            requester_address=USER_1,
            request_type="user",
            status="success",
            source="ipfs",
            duration_ms=15,
            bytes_served=4096,
            timestamp=datetime(2026, 10, 3, 18, 0, tzinfo=timezone.utc),
        )
        record_access_log(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            image_id=3,
            requester_address=USER_1,
            request_type="user",
            status="success",
            source="ipfs",
            duration_ms=15,
            bytes_served=4096,
            timestamp=datetime(2026, 10, 9, 11, 0, tzinfo=timezone.utc),
        )

    # Incomplete-day guard: forecasting 2026-10-10 at 2026-10-09 23:59:59Z MUST fail!
    with get_connection(clean_db) as conn:
        with pytest.raises(QueryValidationError, match="not yet completed in UTC"):
            build_live_ml_features(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=1,
                forecast_date=forecast_d,
                now=premature_now,
            )
        # history_start_date cannot fabricate history before first_full_observed_date.
        with pytest.raises(QueryValidationError, match="cannot precede first_full_observed_date"):
            build_live_ml_features(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=3,
                forecast_date=forecast_d,
                now=valid_now,
                history_start_date=date(2026, 10, 3),
            )

    # Session timezone independence across UTC, Los Angeles, and Tokyo.
    for tz_name in ("UTC", "America/Los_Angeles", "Asia/Tokyo"):
        with get_connection(clean_db) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET TIME ZONE '{tz_name}'")

            daily = get_daily_user_demand(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=1,
                start_date=date(2026, 10, 3),
                end_date=date(2026, 10, 9),
            )
            assert daily == {
                date(2026, 10, 3): 3,
                date(2026, 10, 8): 2,
                date(2026, 10, 9): 4,
            }

            f1 = build_live_ml_features(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=1,
                forecast_date=forecast_d,
                now=valid_now,
            )
            assert f1["is_cold_start"] is False
            assert f1["partial_registration_date"] is None
            assert f1["first_full_observed_date"] == date(2026, 10, 3)
            assert f1["available_history_days"] == 7
            assert f1["feature_source"] == "live_runtime"
            assert f1["features"]["lag1"] == 4
            assert f1["features"]["lag2"] == 2
            assert f1["features"]["lag7"] == 3
            assert f1["features"]["mean7"] == pytest.approx(9.0 / 7.0)
            assert f1["features"]["weekday"] == 5

            # Image 2: observed zero demand (NOT cold-start)
            f2 = build_live_ml_features(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=2,
                forecast_date=forecast_d,
                now=valid_now,
            )
            assert f2["is_cold_start"] is False
            assert f2["available_history_days"] == 7
            assert f2["features"] == {"lag1": 0, "lag2": 0, "lag7": 0, "mean7": 0.0, "weekday": 5}

            # Image 3: mid-day registration on 2026-10-03 -> partial day excluded -> 6 full days -> cold-start!
            f3 = build_live_ml_features(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=3,
                forecast_date=forecast_d,
                now=valid_now,
            )
            assert f3["is_cold_start"] is True
            assert f3["partial_registration_date"] == date(2026, 10, 3)
            assert f3["first_full_observed_date"] == date(2026, 10, 4)
            assert f3["available_history_days"] == 6
            assert f3["missing_history_dates"] == ["2026-10-03"]
            assert f3["daily_counts"]["2026-10-03"] is None
            assert f3["daily_counts"]["2026-10-04"] == 0
            assert f3["daily_counts"]["2026-10-09"] == 1
            assert f3["feature_source"] == "live_runtime_cold_start"

            # Image 4: 0 full days -> cold-start
            f4 = build_live_ml_features(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=4,
                forecast_date=forecast_d,
                now=valid_now,
            )
            assert f4["is_cold_start"] is True
            assert f4["available_history_days"] == 0
            assert f4["feature_source"] == "live_runtime_cold_start"


def test_ml_forecasts_synthetic_vs_live_isolation_and_should_cache_null(clean_db: str) -> None:
    with get_connection(clean_db) as conn:
        _seed_image(conn, image_id=1, dataset_image_id=783)

        live_row = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=1))
        demo_row = save_ml_forecast(conn, **_negative_clipped_forecast_kwargs(image_id=1, dataset_image_id=783))

        assert live_row["predicted_count"] == pytest.approx(13.36970768474754)
        assert live_row["should_cache"] is None
        assert demo_row["clipped_to_zero"] is True
        assert demo_row["raw_prediction"] == pytest.approx(-0.123456)
        assert demo_row["predicted_count"] == 0.0
        assert demo_row["interval_low"] == 0.0
        assert demo_row["interval_high"] == 0.5
        assert demo_row["dataset_image_id"] == 783

        updated = update_ml_forecast_should_cache(
            conn,
            forecast_id=live_row["forecast_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            should_cache=True,
        )
        assert updated is not None and updated["should_cache"] is True

        live_list = list_ml_forecasts(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            mode="live_runtime",
        )
        demo_list = list_ml_forecasts(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            mode="synthetic_demo",
        )
        assert [r["forecast_id"] for r in live_list] == [live_row["forecast_id"]]
        assert [r["forecast_id"] for r in demo_list] == [demo_row["forecast_id"]]
        assert (
            get_ml_forecast(
                conn,
                forecast_id=live_row["forecast_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_B,
                registry_address=REG_ADDR_1,
            )
            is None
        )

    with pytest.raises(psycopg.errors.CheckViolation):
        with get_connection(clean_db) as conn:
            save_ml_forecast(
                conn,
                **_negative_clipped_forecast_kwargs(image_id=1, dataset_image_id=None),
            )
    with pytest.raises(psycopg.errors.CheckViolation):
        with get_connection(clean_db) as conn:
            save_ml_forecast(
                conn,
                **_sample_forecast_kwargs(image_id=1, mode="live_runtime", feature_source="live_runtime", dataset_image_id=783),
            )


def test_cache_plans_byte_limits_mode_isolation_and_fallback_telemetry(clean_db: str) -> None:
    with get_connection(clean_db) as conn:
        plan_live = save_cache_plan(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            mode="live_runtime",
            forecast_date=date(2026, 10, 10),
            capacity_bytes=67_108_864,
            prefetch_budget_bytes=13_421_772,
            status="completed",
            model_sha256=HASH_MODEL,
            items=[{"image_id": 1, "encrypted_size_bytes": 4129, "prefetched": True}],
        )
        plan_demo = save_cache_plan(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            mode="synthetic_demo",
            forecast_date=date(2026, 10, 19),
            capacity_bytes=67_108_864,
            prefetch_budget_bytes=13_421_772,
            status="completed",
            model_sha256=HASH_MODEL,
            items=[{"image_id": 1, "dataset_image_id": 783, "prefetched": True}],
        )
        # Latest live_runtime plan MUST NOT return the newer synthetic_demo plan!
        latest_live = get_latest_cache_plan(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            mode="live_runtime",
        )
        latest_demo = get_latest_cache_plan(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            mode="synthetic_demo",
        )
        assert latest_live is not None and latest_live["plan_id"] == plan_live["plan_id"]
        assert latest_demo is not None and latest_demo["plan_id"] == plan_demo["plan_id"]

        plan_fb = save_cache_plan(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            registry_address=REG_ADDR_1,
            mode="live_runtime",
            forecast_date=date(2026, 10, 11),
            capacity_bytes=67_108_864,
            prefetch_budget_bytes=0,
            status="fallback_lru",
            model_sha256=None,
            fallback_mode=True,
            fallback_reason="Model SHA-256 verification failed",
            items=[],
        )
        assert len(list_cache_plans(conn, chain_id=CHAIN_LOCAL, deployment_id=DEP_A, registry_address=REG_ADDR_1, mode="live_runtime")) == 2
        assert plan_fb["fallback_mode"] is True

    with pytest.raises(psycopg.errors.CheckViolation):
        with get_connection(clean_db) as conn:
            save_cache_plan(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                forecast_date=date(2026, 10, 12),
                capacity_bytes=1024,
                prefetch_budget_bytes=2048,
                status="planned",
                items=[],
            )
    with pytest.raises(psycopg.errors.CheckViolation):
        with get_connection(clean_db) as conn:
            save_cache_plan(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                forecast_date=date(2026, 10, 12),
                capacity_bytes=1024,
                prefetch_budget_bytes=0,
                status="fallback_lru",
                fallback_mode=True,
                fallback_reason=None,
                items=[],
            )


def test_traffic_window_distinguishes_empty_scope_from_partial_day(clean_db: str) -> None:
    scope = dict(chain_id=CHAIN_LOCAL, deployment_id=DEP_A, registry_address=REG_ADDR_1)
    day = date(2026, 10, 10)
    with get_connection(clean_db) as conn:
        empty = get_completed_user_served_bytes(conn, **scope, before_date=day, lookback_days=7)
        assert empty["effective_start_date"] is None
        assert empty["observed_days"] == 0 and empty["daily_bytes"] == {}
        _seed_image(conn, registered_at=datetime(2026, 10, 9, 0, 1, tzinfo=timezone.utc))
        partial = get_completed_user_served_bytes(conn, **scope, before_date=day, lookback_days=7)
        assert partial == {**empty, "effective_start_date": day}


@pytest.mark.parametrize("targeted", [False, True])
def test_oracle_claim_strict_expiry_and_scope(clean_db: str, targeted: bool) -> None:
    now = datetime(2026, 10, 10, tzinfo=timezone.utc)
    scope = dict(chain_id=CHAIN_LOCAL, deployment_id=DEP_A, audit_registry_address=AUDIT_ADDR_1)
    with get_connection(clean_db) as conn:
        _seed_image(conn)
        forecast = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=1))
        job = enqueue_oracle_job(
            conn, **scope, forecast_id=forecast["forecast_id"], image_id=1,
            model_sha256=HASH_MODEL, input_data_hash=HASH_INPUT, max_attempts=2,
        )["job"]
        claim = claim_oracle_job_by_id if targeted else claim_next_oracle_job
        if targeted:
            scope["job_id"] = job["job_id"]
        with pytest.raises(QueryValidationError, match="worker_id"):
            claim(conn, **scope, worker_id="  ", now=now)
        with pytest.raises(QueryValidationError, match="lease_seconds"):
            claim(conn, **scope, worker_id="x", lease_seconds=0, now=now)
        first = claim(conn, **scope, worker_id=" one ", lease_seconds=60, now=now)
        assert first["claimed_by"] == "one"
        boundary = now + timedelta(seconds=60)
        assert claim(conn, **scope, worker_id="two", lease_seconds=60, now=boundary) is None
        later = boundary + timedelta(microseconds=1)
        other_scope = {**scope, "deployment_id": DEP_B}
        assert claim(conn, **other_scope, worker_id="two", lease_seconds=60, now=later) is None
        second = claim(conn, **scope, worker_id="two", lease_seconds=60, now=later)
        assert second["job_id"] == first["job_id"] == job["job_id"]
        assert second["lease_token"] != first["lease_token"]
        assert second["claimed_at"] == second["updated_at"] == later


def test_oracle_jobs_concurrent_idempotency_and_no_double_claim(clean_db: str) -> None:
    with get_connection(clean_db) as conn:
        forecasts = []
        for idx in range(1, 5):
            _seed_image(conn, image_id=idx)
            forecasts.append(save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=idx)))

    # 1) Concurrent idempotent enqueue: 8 threads enqueue the exact same forecast/input.
    f0 = forecasts[0]
    idem0 = compute_oracle_idempotency_key(
        chain_id=CHAIN_LOCAL,
        deployment_id=DEP_A,
        audit_registry_address=AUDIT_ADDR_1,
        image_id=1,
        model_sha256=HASH_MODEL,
        period_start=f0["period_start"],
        period_end=f0["period_end"],
        input_data_hash=HASH_INPUT,
    )
    enqueue_barrier = threading.Barrier(8)

    def _enqueue_race(_i: int) -> dict:
        with get_connection(clean_db) as thread_conn:
            enqueue_barrier.wait()
            return enqueue_oracle_job(
                thread_conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                idempotency_key=idem0,
                forecast_id=f0["forecast_id"],
                image_id=1,
                model_sha256=HASH_MODEL,
                input_data_hash=HASH_INPUT,
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        enq_results = list(pool.map(_enqueue_race, range(8)))

    assert sum(1 for r in enq_results if r["created"]) == 1
    assert len({r["job"]["job_id"] for r in enq_results}) == 1

    # Enqueue 3 additional jobs for images 2..4.
    with get_connection(clean_db) as conn:
        for idx, fc in enumerate(forecasts[1:], start=2):
            enqueue_oracle_job(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                forecast_id=fc["forecast_id"],
                image_id=idx,
                model_sha256=HASH_MODEL,
                input_data_hash=f"{idx:064x}",
                max_attempts=2,
            )

    # 2) Concurrent claim with FOR UPDATE SKIP LOCKED: 8 workers compete for 4 jobs -> 0 double capture!
    claim_barrier = threading.Barrier(8)
    claim_now = datetime(2026, 10, 10, 13, 0, tzinfo=timezone.utc)

    def _claim_race(worker_idx: int) -> int | None:
        with get_connection(clean_db) as thread_conn:
            claim_barrier.wait()
            claimed = claim_next_oracle_job(
                thread_conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id=f"oracle-worker-{worker_idx}",
                lease_seconds=300,
                now=claim_now,
            )
            return None if claimed is None else claimed["job_id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        claimed_ids = list(pool.map(_claim_race, range(8)))

    non_null_claims = [jid for jid in claimed_ids if jid is not None]
    assert len(non_null_claims) == 4
    assert len(set(non_null_claims)) == 4


def test_oracle_jobs_lease_fencing_immutable_nonce_and_reconcile_at_max_attempts(clean_db: str) -> None:
    """Tests lease expiry, stale-worker fencing, immutable tx_nonce, no double-counting, and reconciliation at attempt limit."""
    t0 = datetime(2026, 10, 10, 14, 0, tzinfo=timezone.utc)

    with get_connection(clean_db) as conn:
        _seed_image(conn, image_id=1)
        _seed_image(conn, image_id=2)
        fc1 = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=1))
        fc2 = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=2))

        # Job 1 has max_attempts = 1 so its first submission immediately hits the attempt limit!
        j1 = enqueue_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            forecast_id=fc1["forecast_id"],
            image_id=1,
            model_sha256=HASH_MODEL,
            input_data_hash=HASH_INPUT,
            max_attempts=1,
        )["job"]
        # Job 2 tests pre-broadcast retry exhaustion (max_attempts = 2).
        j2 = enqueue_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            forecast_id=fc2["forecast_id"],
            image_id=2,
            model_sha256=HASH_MODEL,
            input_data_hash="2" * 64,
            max_attempts=2,
        )["job"]

    # Worker 1 claims Job 1 and prepares it, then stalls beyond lease_seconds=60.
    with get_connection(clean_db) as conn:
        c1 = claim_next_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-old",
            lease_seconds=60,
            now=t0,
        )
        assert c1 is not None and c1["job_id"] == j1["job_id"]
        old_token = c1["lease_token"]
        assert old_token is not None

        mark_oracle_job_prepared(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-old",
            lease_token=old_token,
            report_hash=HASH_REPORT,
            input_path="runtime/oracle/j1_in.json",
            report_path="runtime/oracle/j1_out.json",
            report_uri="ipfs://bafybeij1report",
            now=t0 + timedelta(seconds=1),
        )

    # After lease expires (t0 + 61s), Worker 2 takes over Job 1 with a fresh lease_token.
    with get_connection(clean_db) as conn:
        c2 = claim_next_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-new",
            lease_seconds=60,
            now=t0 + timedelta(seconds=61),
        )
        assert c2 is not None and c2["job_id"] == j1["job_id"]
        new_token = c2["lease_token"]
        assert new_token != old_token

        # Stale Worker 1 is fenced out of ALL mutations!
        with pytest.raises(StateTransitionError, match="Stale or unowned lease"):
            mark_oracle_job_submitted(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-old",
                lease_token=old_token,
                tx_hash=TX_HASH_1,
                tx_nonce=7,
                signed_raw_tx_hex=SIGNED_RAW_TX,
            )
        with pytest.raises(StateTransitionError):
            record_oracle_job_retryable_error(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-old",
                lease_token=old_token,
                error_message="stale error",
                next_retry_at=t0 + timedelta(seconds=90),
            )
        with pytest.raises(StateTransitionError):
            mark_oracle_job_terminal(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-old",
                lease_token=old_token,
                status="blocked_paused",
                error_message="stale pause",
            )

        # Worker 2 submits tx with tx_nonce=7 (attempts becomes 1 == max_attempts).
        sub = mark_oracle_job_submitted(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-new",
            lease_token=new_token,
            tx_hash=TX_HASH_1,
            tx_nonce=7,
            signed_raw_tx_hex=SIGNED_RAW_TX,
            now=t0 + timedelta(seconds=62),
        )
        assert sub["status"] == "submitted"
        assert sub["attempts"] == 1
        assert sub["tx_nonce"] == 7

        # Attempting to save a transaction with a DIFFERENT tx_nonce=8 or DIFFERENT tx_hash MUST be rejected!
        with pytest.raises(StateTransitionError, match="Cannot change tx_nonce"):
            mark_oracle_job_submitted(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-new",
                lease_token=new_token,
                tx_hash=TX_HASH_2,
                tx_nonce=8,
                signed_raw_tx_hex=SIGNED_RAW_TX_BUMP,
            )
        with pytest.raises(StateTransitionError, match="immutable submitted tx_hash"):
            mark_oracle_job_submitted(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-new",
                lease_token=new_token,
                tx_hash=TX_HASH_2,
                tx_nonce=7,
                signed_raw_tx_hex=SIGNED_RAW_TX_BUMP,
            )

        # Submitted job MUST NOT be lost to blocked_paused if contract is paused!
        with pytest.raises(StateTransitionError, match="Cannot move submitted oracle job"):
            mark_oracle_job_terminal(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-new",
                lease_token=new_token,
                status="blocked_paused",
                error_message="EnforcedPause",
            )

        # Confirming submitted job with a DIFFERENT tx_hash MUST be rejected!
        with pytest.raises(StateTransitionError, match="does not match persisted submitted tx_hash"):
            mark_oracle_job_confirmed(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-new",
                lease_token=new_token,
                audit_id=101,
                tx_hash=TX_HASH_2,
            )

        # Mismatched signed_raw_tx_hex for the same tx_hash MUST be rejected!
        with pytest.raises(StateTransitionError, match="conflicts"):
            mark_oracle_job_submitted(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-new",
                lease_token=new_token,
                tx_hash=TX_HASH_1,
                tx_nonce=7,
                signed_raw_tx_hex=SIGNED_RAW_TX_BUMP,
            )

        # Idempotent rebroadcast of exact same tx does NOT double-count attempts (remains 1).
        rebroadcast = mark_oracle_job_submitted(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-new",
            lease_token=new_token,
            tx_hash=TX_HASH_1,
            tx_nonce=7,
            signed_raw_tx_hex=SIGNED_RAW_TX,
            now=t0 + timedelta(seconds=63),
        )
        assert rebroadcast["attempts"] == 1

        # Premature failed_permanent while tx outcome is unknown MUST be rejected!
        with pytest.raises(StateTransitionError, match="premature failed_permanent"):
            mark_oracle_job_terminal(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="worker-new",
                lease_token=new_token,
                status="failed_permanent",
                error_message="RPC dropped before receipt",
            )

        # Retryable RPC error on submitted job does NOT increment attempts and does NOT mark failed_permanent!
        after_err = record_oracle_job_retryable_error(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-new",
            lease_token=new_token,
            error_message="RPC timeout while polling receipt",
            next_retry_at=t0 + timedelta(seconds=70),
            now=t0 + timedelta(seconds=65),
        )
        assert after_err["status"] == "submitted"
        assert after_err["attempts"] == 1
        assert after_err["claimed_by"] is None
        assert after_err["lease_token"] is None

    # After restart at t0 + 75s, Job 1 (attempts == max_attempts == 1!) is STILL claimable and confirmable!
    with get_connection(clean_db) as conn:
        recoverable = list_recoverable_submitted_oracle_jobs(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
        )
        assert [r["job_id"] for r in recoverable] == [j1["job_id"]]

        c3 = claim_next_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-reconcile",
            lease_seconds=60,
            now=t0 + timedelta(seconds=75),
        )
        assert c3 is not None and c3["job_id"] == j1["job_id"]
        confirmed = mark_oracle_job_confirmed(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-reconcile",
            lease_token=c3["lease_token"],
            audit_id=101,
            tx_hash=TX_HASH_1,
            now=t0 + timedelta(seconds=76),
        )
        assert confirmed["status"] == "confirmed"
        assert confirmed["audit_id"] == 101
        assert confirmed["claimed_by"] is None
        assert confirmed["lease_token"] is None

        # Pre-broadcast Job 2: 2 transient failures exhaust max_attempts=2 -> failed_permanent cleanly.
        j2_claim1 = claim_next_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-j2",
            now=t0 + timedelta(seconds=80),
        )
        assert j2_claim1 is not None and j2_claim1["job_id"] == j2["job_id"]
        e1 = record_oracle_job_retryable_error(
            conn,
            job_id=j2["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-j2",
            lease_token=j2_claim1["lease_token"],
            error_message="IPFS pin timeout #1",
            next_retry_at=t0 + timedelta(seconds=85),
            now=t0 + timedelta(seconds=81),
        )
        assert e1["status"] == "pending" and e1["attempts"] == 1

        j2_claim2 = claim_next_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-j2",
            now=t0 + timedelta(seconds=86),
        )
        assert j2_claim2 is not None and j2_claim2["job_id"] == j2["job_id"]
        e2 = record_oracle_job_retryable_error(
            conn,
            job_id=j2["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="worker-j2",
            lease_token=j2_claim2["lease_token"],
            error_message="IPFS pin timeout #2",
            next_retry_at=t0 + timedelta(seconds=95),
            now=t0 + timedelta(seconds=87),
        )
        assert e2["status"] == "failed_permanent" and e2["attempts"] == 2
        assert (
            get_oracle_job(
                conn,
                job_id=j1["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_B,
                audit_registry_address=AUDIT_ADDR_1,
            )
            is None
        )


def test_notifications_deduplication_read_state_and_chain_sync_checkpoint(clean_db: str) -> None:
    with get_connection(clean_db) as conn:
        first = insert_notification(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            contract_address=ACCESS_ADDR_1,
            recipient_address=OWNER_1,
            event_name="AccessPurchased",
            contract_name="AccessPayment",
            image_id=1,
            tx_hash=TX_HASH_1,
            block_number=15,
            log_index=0,
            payload={"buyer": USER_1.lower(), "priceWei": "1000000000000000"},
        )
        dup = insert_notification(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            contract_address=ACCESS_ADDR_1,
            recipient_address=OWNER_1,
            event_name="AccessPurchased",
            contract_name="AccessPayment",
            image_id=1,
            tx_hash=TX_HASH_1,
            block_number=15,
            log_index=0,
            payload={"buyer": USER_1.lower(), "priceWei": "1000000000000000"},
        )
        buyer_notif = insert_notification(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            contract_address=ACCESS_ADDR_1,
            recipient_address=USER_1,
            event_name="AccessPurchased",
            contract_name="AccessPayment",
            image_id=1,
            tx_hash=TX_HASH_1,
            block_number=15,
            log_index=0,
            payload={"owner": OWNER_1.lower()},
        )
        other_dep = insert_notification(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_B,
            contract_address=ACCESS_ADDR_1,
            recipient_address=OWNER_1,
            event_name="AccessPurchased",
            contract_name="AccessPayment",
            image_id=1,
            tx_hash=TX_HASH_1,
            block_number=15,
            log_index=0,
            payload={},
        )
        assert first["created"] is True
        assert dup["created"] is False
        assert dup["notification"]["notification_id"] == first["notification"]["notification_id"]
        assert buyer_notif["created"] is True
        assert other_dep["created"] is True

        assert (
            mark_notification_read(
                conn,
                notification_id=first["notification"]["notification_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                recipient_address=USER_1,
            )
            is None
        )
        marked = mark_notification_read(
            conn,
            notification_id=first["notification"]["notification_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            recipient_address=OWNER_1,
        )
        assert marked is not None and marked["is_read"] is True
        assert (
            list_notifications(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                recipient_address=OWNER_1,
                unread_only=True,
            )
            == []
        )
        assert (
            mark_all_notifications_read(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                recipient_address=USER_1,
            )
            == 1
        )

        cp1 = upsert_chain_sync_state(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            contract_address=ACCESS_ADDR_1,
            last_synced_block=120,
        )
        cp2 = upsert_chain_sync_state(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            contract_address=ACCESS_ADDR_1,
            last_synced_block=90,
        )
        assert cp1["last_synced_block"] == 120
        assert cp2["last_synced_block"] == 120
        fetched_cp = get_chain_sync_state(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            contract_address=ACCESS_ADDR_1,
        )
        assert fetched_cp is not None and fetched_cp["last_synced_block"] == 120


def test_sql_parameterization_rollback_on_error_and_persistence_across_reconnect(clean_db: str) -> None:
    sqli_title = "'; DROP TABLE images; --"
    sqli_dep = "dep' OR '1'='1"

    with get_connection(clean_db) as conn:
        inserted = insert_image(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=sqli_dep,
            registry_address=REG_ADDR_1,
            image_id=1,
            owner_address=OWNER_1,
            title=sqli_title,
            mime_type="image/webp",
            size_bytes=2048,
            encrypted_size_bytes=2081,
            cid="bafybeisqli001",
            original_hash=HASH_ORIG,
            cold_path="runtime/cold/sqli.enc",
        )
        assert inserted["title"] == sqli_title

    with get_connection(clean_db) as conn:
        fetched = get_image(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=sqli_dep,
            registry_address=REG_ADDR_1,
            image_id=1,
        )
        assert fetched is not None
        assert fetched["title"] == sqli_title

    with pytest.raises(RuntimeError, match="simulated failure"):
        with get_connection(clean_db) as conn:
            _seed_image(conn, image_id=50)
            raise RuntimeError("simulated failure")

    with get_connection(clean_db) as conn:
        assert (
            get_image(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                registry_address=REG_ADDR_1,
                image_id=50,
            )
            is None
        )


def test_in_place_schema_upgrade_from_legacy_preserves_existing_data(clean_db: str) -> None:
    """Verify schema.sql upgrades an existing pre-LAB3-06R schema in place without losing rows."""
    temp_schema = "lab3_upgrade_test_tmp"
    with get_connection(clean_db) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA IF EXISTS {temp_schema} CASCADE")
                cur.execute(f"CREATE SCHEMA {temp_schema}")
                cur.execute(f"SET LOCAL search_path TO {temp_schema}")

                # Create minimal legacy LAB3-06 tables (weak NaN = NaN, no cache_plans.mode, no oracle_jobs.lease_token).
                cur.execute(
                    """
                    CREATE TABLE images (
                        chain_id NUMERIC(78, 0) NOT NULL,
                        deployment_id TEXT NOT NULL,
                        registry_address TEXT NOT NULL,
                        image_id NUMERIC(78, 0) NOT NULL,
                        owner_address TEXT NOT NULL,
                        title TEXT NOT NULL,
                        mime_type TEXT NOT NULL,
                        size_bytes BIGINT NOT NULL,
                        encrypted_size_bytes BIGINT NOT NULL,
                        cid TEXT NOT NULL,
                        original_hash TEXT NOT NULL,
                        cold_path TEXT NOT NULL,
                        dataset_image_id INTEGER NULL,
                        registered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (chain_id, deployment_id, registry_address, image_id)
                    );
                    CREATE TABLE ml_forecasts (
                        forecast_id BIGSERIAL PRIMARY KEY,
                        chain_id NUMERIC(78, 0) NOT NULL,
                        deployment_id TEXT NOT NULL,
                        registry_address TEXT NOT NULL,
                        image_id NUMERIC(78, 0) NOT NULL,
                        model_sha256 TEXT NOT NULL,
                        forecast_date DATE NOT NULL,
                        period_start TIMESTAMPTZ NOT NULL,
                        period_end TIMESTAMPTZ NOT NULL,
                        mode TEXT NOT NULL,
                        feature_source TEXT NOT NULL,
                        dataset_image_id INTEGER NULL,
                        features_json JSONB NOT NULL,
                        raw_prediction DOUBLE PRECISION NOT NULL CHECK (raw_prediction = raw_prediction),
                        predicted_count DOUBLE PRECISION NOT NULL CHECK (predicted_count = predicted_count),
                        interval_low DOUBLE PRECISION NOT NULL CHECK (interval_low = interval_low),
                        interval_high DOUBLE PRECISION NOT NULL CHECK (interval_high = interval_high),
                        nominal_coverage DOUBLE PRECISION NOT NULL DEFAULT 0.80,
                        clipped_to_zero BOOLEAN NOT NULL DEFAULT FALSE,
                        shap_values_json JSONB NOT NULL,
                        base_value DOUBLE PRECISION NOT NULL CHECK (base_value = base_value),
                        should_cache BOOLEAN NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT chk_ml_forecasts_clipping CHECK (
                            (clipped_to_zero = TRUE AND predicted_count = 0.0 AND raw_prediction < 0.0)
                            OR (clipped_to_zero = FALSE AND raw_prediction >= 0.0)
                        ),
                        CONSTRAINT fk_ml_forecasts_image
                            FOREIGN KEY (chain_id, deployment_id, registry_address, image_id)
                            REFERENCES images (chain_id, deployment_id, registry_address, image_id),
                        CONSTRAINT uq_ml_forecasts_scope_ref
                            UNIQUE (forecast_id, chain_id, deployment_id, image_id)
                    );
                    CREATE TABLE cache_plans (
                        plan_id BIGSERIAL PRIMARY KEY,
                        chain_id NUMERIC(78, 0) NOT NULL,
                        deployment_id TEXT NOT NULL,
                        registry_address TEXT NOT NULL,
                        model_sha256 TEXT NULL,
                        forecast_date DATE NOT NULL,
                        capacity_bytes BIGINT NOT NULL,
                        prefetch_budget_bytes BIGINT NOT NULL,
                        status TEXT NOT NULL,
                        fallback_mode BOOLEAN NOT NULL DEFAULT FALSE,
                        fallback_reason TEXT NULL,
                        items_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE TABLE oracle_jobs (
                        job_id BIGSERIAL PRIMARY KEY,
                        chain_id NUMERIC(78, 0) NOT NULL,
                        deployment_id TEXT NOT NULL,
                        audit_registry_address TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL UNIQUE,
                        forecast_id BIGINT NOT NULL,
                        image_id NUMERIC(78, 0) NOT NULL,
                        model_sha256 TEXT NOT NULL,
                        input_data_hash TEXT NOT NULL,
                        report_hash TEXT NULL,
                        input_path TEXT NULL,
                        report_path TEXT NULL,
                        report_uri TEXT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL DEFAULT 5,
                        tx_hash TEXT NULL,
                        tx_nonce NUMERIC(20, 0) NULL,
                        signed_raw_tx_hex TEXT NULL,
                        audit_id NUMERIC(78, 0) NULL,
                        last_error TEXT NULL,
                        claimed_by TEXT NULL,
                        claimed_at TIMESTAMPTZ NULL,
                        next_retry_at TIMESTAMPTZ NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT fk_oracle_jobs_forecast_scope
                            FOREIGN KEY (forecast_id, chain_id, deployment_id, image_id)
                            REFERENCES ml_forecasts (forecast_id, chain_id, deployment_id, image_id)
                    );
                    """
                )

                # Seed valid pre-upgrade rows across all 4 upgraded tables.
                _seed_image(conn, image_id=1, dataset_image_id=783)
                fc = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=1))
                cur.execute(
                    """
                    INSERT INTO cache_plans (
                        chain_id, deployment_id, registry_address, model_sha256,
                        forecast_date, capacity_bytes, prefetch_budget_bytes, status, items_json
                    )
                    VALUES (31337, %s, %s, %s, DATE '2026-10-10', 10000, 2000, 'completed', '[]'::jsonb)
                    """,
                    (DEP_A, REG_ADDR_1.lower(), HASH_MODEL),
                )
                cur.execute(
                    """
                    INSERT INTO oracle_jobs (
                        chain_id, deployment_id, audit_registry_address, idempotency_key,
                        forecast_id, image_id, model_sha256, input_data_hash, claimed_by, claimed_at
                    )
                    VALUES (31337, %s, %s, %s, %s, 1, %s, %s, 'legacy-worker', CURRENT_TIMESTAMP)
                    """,
                    (DEP_A, AUDIT_ADDR_1.lower(), "9" * 64, fc["forecast_id"], HASH_MODEL, HASH_INPUT),
                )

                # Apply schema.sql in-place reconciliation twice!
                init_schema(conn=conn)
                init_schema(conn=conn)

                # Verify pre-existing data survived 100% intact with upgraded columns populated.
                cur.execute("SELECT mode FROM cache_plans")
                assert cur.fetchone()["mode"] == "live_runtime"
                cur.execute("SELECT claimed_by, lease_token FROM oracle_jobs")
                oj = cur.fetchone()
                assert oj["claimed_by"] == "legacy-worker"
                assert oj["lease_token"] is not None and len(oj["lease_token"]) >= 16

                # Verify hardened NaN CHECK is now enforced on upgraded ml_forecasts!
                cur.execute("SAVEPOINT sp_nan")
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.execute(
                        """
                        INSERT INTO ml_forecasts (
                            chain_id, deployment_id, registry_address, image_id, model_sha256,
                            forecast_date, period_start, period_end, mode, feature_source,
                            dataset_image_id, features_json, raw_prediction, predicted_count,
                            interval_low, interval_high, nominal_coverage, clipped_to_zero,
                            shap_values_json, base_value
                        )
                        VALUES (
                            31337, %s, %s, 1, %s,
                            DATE '2026-10-10',
                            TIMESTAMPTZ '2026-10-10 00:00:00+00',
                            TIMESTAMPTZ '2026-10-11 00:00:00+00',
                            'live_runtime', 'live_runtime', NULL,
                            '{"lag1": 1, "lag2": 1, "lag7": 1, "mean7": 1.0, "weekday": 5}'::jsonb,
                            'NaN'::double precision, 'NaN'::double precision,
                            0.0, 1.0, 0.8, FALSE,
                            '[{"feature":"lag1"},{"feature":"lag2"},{"feature":"lag7"},{"feature":"mean7"},{"feature":"weekday"}]'::jsonb,
                            0.0
                        )
                        """,
                        (DEP_A, REG_ADDR_1.lower(), HASH_MODEL),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_nan")
        finally:
            with conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA IF EXISTS {temp_schema} CASCADE")


def test_oracle_jobs_priority_targeted_claim_defer_and_pause_resume(clean_db: str) -> None:
    """LAB3-07R DB regressions:
    - submitted jobs are prioritized ahead of older pending/prepared jobs;
    - claim_oracle_job_by_id claims only the requested job_id;
    - consume_attempt=False defers without burning attempts or triggering failed_permanent;
    - pre-committed report_hash is enforced on idempotent enqueue and pending->prepared;
    - requeue_paused_oracle_jobs restores blocked_paused jobs preserving immutable report fields.
    """
    t0 = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
    rep_hash_1 = "1" * 64
    rep_hash_2 = "2" * 64

    with get_connection(clean_db) as conn:
        _seed_image(conn, image_id=1)
        _seed_image(conn, image_id=2)
        fc1 = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=1))
        fc2 = save_ml_forecast(conn, **_sample_forecast_kwargs(image_id=2))

        j1 = enqueue_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            forecast_id=fc1["forecast_id"],
            image_id=1,
            model_sha256=HASH_MODEL,
            input_data_hash="a" * 64,
            max_attempts=1,
            report_hash=rep_hash_1,
            input_path="runtime/oracle/31337/dep-a/input_1.json",
            report_path="runtime/oracle/31337/dep-a/report_1.json",
        )["job"]
        j2 = enqueue_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            forecast_id=fc2["forecast_id"],
            image_id=2,
            model_sha256=HASH_MODEL,
            input_data_hash="b" * 64,
            max_attempts=2,
            report_hash=rep_hash_2,
            input_path="runtime/oracle/31337/dep-a/input_2.json",
            report_path="runtime/oracle/31337/dep-a/report_2.json",
        )["job"]

        # Enqueue collision with differing report_hash must fail closed!
        with pytest.raises(StateTransitionError, match="immutable report_hash"):
            enqueue_oracle_job(
                conn,
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                forecast_id=fc1["forecast_id"],
                image_id=1,
                model_sha256=HASH_MODEL,
                input_data_hash="a" * 64,
                report_hash="9" * 64,
            )

        # Claim specifically Job 2 (not older Job 1!), prepare, submit, release via retryable error.
        c2 = claim_oracle_job_by_id(
            conn,
            job_id=j2["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-target",
            now=t0,
        )
        assert c2 is not None and c2["job_id"] == j2["job_id"]

        # Mismatched report_hash during pending->prepared must fail!
        with pytest.raises(StateTransitionError, match="mismatched pre-committed report_hash"):
            mark_oracle_job_prepared(
                conn,
                job_id=j2["job_id"],
                chain_id=CHAIN_LOCAL,
                deployment_id=DEP_A,
                audit_registry_address=AUDIT_ADDR_1,
                worker_id="w-target",
                lease_token=c2["lease_token"],
                report_hash="8" * 64,
                input_path="runtime/oracle/31337/dep-a/input_2.json",
                report_path="runtime/oracle/31337/dep-a/report_2.json",
                report_uri="ipfs://bafybeij2",
                now=t0,
            )

        mark_oracle_job_prepared(
            conn,
            job_id=j2["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-target",
            lease_token=c2["lease_token"],
            report_hash=rep_hash_2,
            input_path="runtime/oracle/31337/dep-a/input_2.json",
            report_path="runtime/oracle/31337/dep-a/report_2.json",
            report_uri="ipfs://bafybeij2",
            now=t0,
        )
        mark_oracle_job_submitted(
            conn,
            job_id=j2["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-target",
            lease_token=c2["lease_token"],
            tx_hash=TX_HASH_1,
            tx_nonce=0,
            signed_raw_tx_hex="0x02f801",
            now=t0,
        )
        record_oracle_job_retryable_error(
            conn,
            job_id=j2["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-target",
            lease_token=c2["lease_token"],
            error_message="awaiting receipt",
            next_retry_at=t0 + timedelta(seconds=1),
            now=t0,
        )

        # claim_next_oracle_job MUST prioritize submitted Job 2 ahead of older pending Job 1!
        prio = claim_next_oracle_job(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-prio",
            now=t0 + timedelta(seconds=5),
        )
        assert prio is not None and prio["job_id"] == j2["job_id"] and prio["status"] == "submitted"

        # Job 1 (max_attempts=1) deferred with consume_attempt=False keeps attempts=0 & status='prepared'!
        c1 = claim_oracle_job_by_id(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-j1",
            now=t0 + timedelta(seconds=5),
        )
        assert c1 is not None
        mark_oracle_job_prepared(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-j1",
            lease_token=c1["lease_token"],
            report_hash=rep_hash_1,
            input_path="runtime/oracle/31337/dep-a/input_1.json",
            report_path="runtime/oracle/31337/dep-a/report_1.json",
            report_uri="ipfs://bafybeij1",
            now=t0 + timedelta(seconds=5),
        )
        deferred = record_oracle_job_retryable_error(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-j1",
            lease_token=c1["lease_token"],
            error_message="waiting for nonce",
            next_retry_at=t0 + timedelta(seconds=10),
            consume_attempt=False,
            now=t0 + timedelta(seconds=5),
        )
        assert deferred["status"] == "prepared"
        assert deferred["attempts"] == 0

        # Pause -> resume via requeue_paused_oracle_jobs preserves report_hash & report_uri!
        c1_again = claim_oracle_job_by_id(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-j1",
            now=t0 + timedelta(seconds=15),
        )
        assert c1_again is not None
        mark_oracle_job_terminal(
            conn,
            job_id=j1["job_id"],
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            worker_id="w-j1",
            lease_token=c1_again["lease_token"],
            status="blocked_paused",
            error_message="paused",
            now=t0 + timedelta(seconds=15),
        )
        resumed = requeue_paused_oracle_jobs(
            conn,
            chain_id=CHAIN_LOCAL,
            deployment_id=DEP_A,
            audit_registry_address=AUDIT_ADDR_1,
            job_id=j1["job_id"],
            now=t0 + timedelta(seconds=20),
        )
        assert len(resumed) == 1
        assert resumed[0]["status"] == "prepared"
        assert resumed[0]["report_hash"] == rep_hash_1
        assert resumed[0]["report_uri"] == "ipfs://bafybeij1"
        assert resumed[0]["attempts"] == 0
