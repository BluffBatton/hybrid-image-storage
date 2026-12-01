"""Minimal PostgreSQL 18 connection, secret redaction, test-DB guards, and schema init.

Uses direct context-managed psycopg connections without ORM or connection pool
dependencies (KISS/YAGNI, Lab 3 specification §5).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

SCHEMA_PATH = Path(__file__).resolve().with_name("schema.sql")
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5

_SENSITIVE_QUERY_KEYS = frozenset({"password", "passfile", "pgpassfile", "sslpassword"})
_FORBIDDEN_TEST_URI_QUERY_OVERRIDES = frozenset(
    {"dbname", "database", "service", "host", "hostaddr", "port", "passfile", "pgpassfile"}
)
_LOOPBACK_HOSTS = frozenset({"", "localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})
_RESERVED_NON_TEST_DBS = frozenset({"postgres", "template0", "template1", "image_storage"})
_RESERVED_NON_TEST_USERS = frozenset({"postgres", "image_app"})

_URI_PASS_FALLBACK_RE = re.compile(r"(://[^:/@\s]+:)([^@\s]+)(@)")
_KV_PASS_FALLBACK_RE = re.compile(
    r"(?i)\b(password|passfile|pgpassfile|sslpassword)\s*=\s*(?:'[^']*'|\"[^\"]*\"|\S+)"
)

ALL_APPLICATION_TABLES_TRUNCATE_ORDER = (
    "oracle_jobs",
    "ml_forecasts",
    "access_log",
    "cache_plans",
    "pending_uploads",
    "images",
    "notifications",
    "chain_sync_state",
    "auth_nonces",
)


class DatabaseError(RuntimeError):
    """Base error for PostgreSQL configuration, connectivity, and transaction failures."""


class DatabaseConnectionError(DatabaseError):
    """Raised when DATABASE_URL is missing/invalid or PostgreSQL is unreachable."""


class UnsafeTestDatabaseError(DatabaseError):
    """Raised when a destructive test cleanup is attempted against a non-test database."""


def _fallback_redact(raw: str) -> str:
    masked = _URI_PASS_FALLBACK_RE.sub(r"\1***\3", raw)
    masked = _KV_PASS_FALLBACK_RE.sub(r"\1=***", masked)
    return masked


def redact_database_url(dsn: str) -> str:
    """Mask passwords/passfiles across URI authority, URI query params, and libpq conninfo.

    Never raises ValueError even when given a malformed port or broken DSN string.
    """
    if not isinstance(dsn, str):
        return "<invalid-database-url>"
    text = dsn.strip()
    if not text:
        return "<empty-database-url>"

    if "://" in text:
        try:
            parsed = urlsplit(text)
            raw_netloc = parsed.netloc
            if "@" in raw_netloc:
                userinfo, hostpart = raw_netloc.rsplit("@", 1)
                if ":" in userinfo:
                    user, _ = userinfo.split(":", 1)
                    safe_netloc = f"{user}:***@{hostpart}"
                else:
                    safe_netloc = raw_netloc
            else:
                safe_netloc = raw_netloc

            safe_query = parsed.query
            if parsed.query:
                pairs = parse_qsl(parsed.query, keep_blank_values=True)
                redacted_pairs = [
                    (k, "***" if k.lower() in _SENSITIVE_QUERY_KEYS else v)
                    for k, v in pairs
                ]
                safe_query = urlencode(redacted_pairs, safe="*")

            return urlunsplit((parsed.scheme, safe_netloc, parsed.path, safe_query, ""))
        except ValueError:
            return _fallback_redact(text)

    try:
        params = conninfo_to_dict(text)
        parts = [
            f"{k}=***" if k.lower() in _SENSITIVE_QUERY_KEYS else f"{k}={v}"
            for k, v in params.items()
        ]
        return " ".join(parts)
    except Exception:
        return _fallback_redact(text)


def parse_database_conninfo(dsn: str) -> dict[str, str]:
    """Parse effective libpq connection parameters using psycopg.conninfo.conninfo_to_dict."""
    if not isinstance(dsn, str) or not dsn.strip():
        raise DatabaseConnectionError("PostgreSQL connection string must be non-empty.")
    try:
        raw = conninfo_to_dict(dsn.strip())
    except Exception as exc:
        raise DatabaseConnectionError(
            f"Invalid PostgreSQL connection string ({redact_database_url(dsn)}): {exc}"
        ) from exc
    return {str(k).lower(): str(v) for k, v in raw.items() if v is not None}


def _canonical_host_key(params: dict[str, str]) -> str:
    host = (params.get("hostaddr") or params.get("host") or "").strip().lower()
    if host in _LOOPBACK_HOSTS:
        return "loopback"
    return host


def _canonical_port(params: dict[str, str]) -> str:
    port_raw = params.get("port", "5432").strip() or "5432"
    if not port_raw.isdigit() or not (1 <= int(port_raw) <= 65535):
        raise DatabaseConnectionError(f"Invalid PostgreSQL port '{port_raw}' in connection parameters.")
    return str(int(port_raw))


def _is_allowed_test_db_name(db_name: str) -> bool:
    cleaned = db_name.strip().lower()
    if not cleaned or cleaned in _RESERVED_NON_TEST_DBS:
        return False
    return cleaned.endswith("_test") or cleaned.startswith("test_")


def _is_allowed_test_role(role_name: str) -> bool:
    cleaned = role_name.strip().lower()
    if not cleaned or cleaned in _RESERVED_NON_TEST_USERS:
        return False
    return cleaned.endswith("_test") or cleaned.startswith("test_")


def resolve_database_url(
    database_url: str | None = None,
    *,
    env_var: str = "DATABASE_URL",
) -> str:
    """Resolve and validate PostgreSQL connection URL/conninfo from argument or environment."""
    dsn = (database_url if database_url is not None else os.environ.get(env_var, "")).strip()
    if not dsn:
        raise DatabaseConnectionError(
            f"Missing PostgreSQL connection URL. Set {env_var} in environment or local .env."
        )
    params = parse_database_conninfo(dsn)
    if not params.get("dbname", "").strip():
        raise DatabaseConnectionError(
            f"PostgreSQL connection string ({redact_database_url(dsn)}) does not specify a dbname."
        )
    _canonical_port(params)
    return dsn


def extract_database_name(database_url: str) -> str:
    """Extract the effective target database name according to libpq parameter rules."""
    params = parse_database_conninfo(database_url)
    return params.get("dbname", "").strip()


def assert_test_database_url(
    test_database_url: str,
    *,
    working_database_url: str | None = None,
) -> dict[str, str]:
    """Fail-closed static guard preventing destructive tests from targeting a non-test DB.

    Checks effective libpq parameters (not just URI path), blocks query-param overrides
    such as ?dbname=..., canonicalizes loopback host aliases (localhost/127.0.0.1/::1),
    and verifies effective target differs from DATABASE_URL.
    """
    resolved_test = resolve_database_url(test_database_url, env_var="TEST_DATABASE_URL")

    # Reject URI query parameters that override target database, host, port, or service.
    if "://" in resolved_test:
        try:
            parsed = urlsplit(resolved_test)
        except ValueError as exc:
            raise UnsafeTestDatabaseError(
                f"Malformed TEST_DATABASE_URL ({redact_database_url(resolved_test)})."
            ) from exc
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
            if key.lower() in _FORBIDDEN_TEST_URI_QUERY_OVERRIDES:
                raise UnsafeTestDatabaseError(
                    f"TEST_DATABASE_URL must not override connection target via query parameter '{key}'."
                )

    test_params = parse_database_conninfo(resolved_test)
    if "service" in test_params or "passfile" in test_params:
        raise UnsafeTestDatabaseError(
            "TEST_DATABASE_URL must specify explicit host/port/dbname without libpq service indirection."
        )

    test_db_name = test_params.get("dbname", "").strip()
    if not _is_allowed_test_db_name(test_db_name):
        raise UnsafeTestDatabaseError(
            f"Refusing destructive test operations on database '{test_db_name}': "
            "effective dbname must start with 'test_' or end with '_test' and cannot be a working DB."
        )

    test_user = test_params.get("user", "").strip()
    if not _is_allowed_test_role(test_user):
        raise UnsafeTestDatabaseError(
            f"Refusing destructive test operations with role '{test_user or '<unset>'}': "
            "TEST_DATABASE_URL must use a dedicated test role (starting with 'test_' or ending with '_test')."
        )

    test_target = (
        _canonical_host_key(test_params),
        _canonical_port(test_params),
        test_db_name.lower(),
    )

    working_url = (
        working_database_url
        if working_database_url is not None
        else os.environ.get("DATABASE_URL", "").strip()
    )
    if working_url:
        try:
            work_params = parse_database_conninfo(working_url)
            work_db_name = work_params.get("dbname", "").strip().lower()
            work_user = work_params.get("user", "").strip().lower()
            work_target = (
                _canonical_host_key(work_params),
                _canonical_port(work_params),
                work_db_name,
            )
            if work_target == test_target:
                raise UnsafeTestDatabaseError(
                    f"TEST_DATABASE_URL resolves to the exact same target as DATABASE_URL ('{test_db_name}')."
                )
            if work_user and test_user.lower() == work_user:
                raise UnsafeTestDatabaseError(
                    f"TEST_DATABASE_URL role '{test_user}' must differ from working DATABASE_URL role '{work_user}'."
                )
        except UnsafeTestDatabaseError:
            raise
        except DatabaseConnectionError:
            pass

    return test_params


def assert_connected_to_test_database(
    conn: psycopg.Connection,
    *,
    expected_db_name: str,
    expected_user: str | None = None,
    working_database_url: str | None = None,
) -> dict[str, str]:
    """Runtime fail-closed check of actual current_database() and dedicated test role."""
    with conn.cursor() as cur:
        cur.execute("SELECT current_database() AS db_name, current_user AS db_user")
        row = cur.fetchone()
    if row is None:
        raise UnsafeTestDatabaseError("Failed to query current_database() on active test connection.")

    actual_db = str(row["db_name"]).strip()
    actual_user = str(row["db_user"]).strip()

    if actual_db != expected_db_name:
        raise UnsafeTestDatabaseError(
            f"Connected database '{actual_db}' does not match expected test database '{expected_db_name}'."
        )
    if not _is_allowed_test_db_name(actual_db):
        raise UnsafeTestDatabaseError(
            f"Refusing destructive test operation on connected database '{actual_db}'."
        )
    if expected_user is not None and actual_user != expected_user:
        raise UnsafeTestDatabaseError(
            f"Connected PostgreSQL role '{actual_user}' does not match expected test role '{expected_user}'."
        )
    if not _is_allowed_test_role(actual_user):
        raise UnsafeTestDatabaseError(
            f"Refusing destructive test operation using non-test PostgreSQL role '{actual_user}'."
        )

    working_url = (
        working_database_url
        if working_database_url is not None
        else os.environ.get("DATABASE_URL", "").strip()
    )
    if working_url:
        try:
            work_params = parse_database_conninfo(working_url)
            work_db = work_params.get("dbname", "").strip().lower()
            work_user = work_params.get("user", "").strip().lower()
            if work_db and actual_db.lower() == work_db:
                raise UnsafeTestDatabaseError(
                    f"Connected test database '{actual_db}' matches working DATABASE_URL dbname."
                )
            if work_user and actual_user.lower() == work_user:
                raise UnsafeTestDatabaseError(
                    f"Connected test role '{actual_user}' matches working DATABASE_URL role."
                )
        except UnsafeTestDatabaseError:
            raise
        except DatabaseConnectionError:
            pass

    return {"database": actual_db, "user": actual_user}


def truncate_test_tables(
    conn: psycopg.Connection,
    *,
    expected_db_name: str,
    expected_user: str | None = None,
    working_database_url: str | None = None,
) -> None:
    """Truncate the 9 application tables in the verified test DB without CASCADE."""
    assert_connected_to_test_database(
        conn,
        expected_db_name=expected_db_name,
        expected_user=expected_user,
        working_database_url=working_database_url,
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            TRUNCATE TABLE
                oracle_jobs,
                ml_forecasts,
                access_log,
                cache_plans,
                pending_uploads,
                images,
                notifications,
                chain_sync_state,
                auth_nonces
            RESTART IDENTITY
            """
        )


def init_test_schema(
    conn: psycopg.Connection,
    *,
    expected_db_name: str,
    expected_user: str | None = None,
    working_database_url: str | None = None,
    schema_path: Path = SCHEMA_PATH,
) -> None:
    """Verify current_database() and dedicated test role BEFORE running init_schema on the same connection."""
    assert_connected_to_test_database(
        conn,
        expected_db_name=expected_db_name,
        expected_user=expected_user,
        working_database_url=working_database_url,
    )
    init_schema(conn=conn, schema_path=schema_path)


@contextmanager
def get_connection(
    database_url: str | None = None,
    *,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT_SECONDS,
    autocommit: bool = False,
) -> Iterator[psycopg.Connection]:
    """Open a UTC-configured PostgreSQL connection with automatic commit/rollback.

    When autocommit=False (default):
    - commits on clean context exit;
    - rolls back on any exception before re-raising;
    - always closes the connection.
    """
    dsn = resolve_database_url(database_url)
    try:
        conn = psycopg.connect(
            dsn,
            row_factory=dict_row,
            connect_timeout=connect_timeout,
            autocommit=autocommit,
            options="-c TimeZone=UTC",
        )
    except psycopg.Error as exc:
        raise DatabaseConnectionError(
            f"Failed to connect to PostgreSQL ({redact_database_url(dsn)}): {exc}"
        ) from exc

    try:
        yield conn
        if not autocommit:
            conn.commit()
    except Exception:
        if not autocommit:
            try:
                conn.rollback()
            except psycopg.Error:
                pass
        raise
    finally:
        conn.close()


def init_schema(
    database_url: str | None = None,
    *,
    conn: psycopg.Connection | None = None,
    schema_path: Path = SCHEMA_PATH,
) -> None:
    """Idempotently initialize and reconcile backend/db/schema.sql inside a transaction."""
    sql_text = schema_path.read_text(encoding="utf-8")
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute(sql_text)
        return

    with get_connection(database_url) as managed_conn:
        with managed_conn.cursor() as cur:
            cur.execute(sql_text)


def check_database_health(database_url: str | None = None) -> dict[str, str]:
    """Verify PostgreSQL connectivity and return server version and active database name."""
    with get_connection(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database() AS db_name, version() AS server_version")
            row = cur.fetchone()
    if row is None:
        raise DatabaseConnectionError("PostgreSQL health query returned no rows.")
    return {
        "database": str(row["db_name"]),
        "version": str(row["server_version"]),
    }
