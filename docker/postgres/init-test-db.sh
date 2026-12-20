#!/bin/sh
set -eu

TEST_DB="${POSTGRES_TEST_DB:-image_storage_test}"
TEST_USER="${POSTGRES_TEST_USER:-image_app_test}"
TEST_PASSWORD="${POSTGRES_TEST_PASSWORD:-}"

if [ -z "$TEST_PASSWORD" ]; then
  echo "ERROR: POSTGRES_TEST_PASSWORD must be set to provision isolated test role '$TEST_USER'." >&2
  exit 1
fi

if [ "$TEST_USER" = "$POSTGRES_USER" ]; then
  echo "ERROR: POSTGRES_TEST_USER ('$TEST_USER') must differ from working POSTGRES_USER ('$POSTGRES_USER')." >&2
  exit 1
fi

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v test_db="$TEST_DB" \
  -v work_db="$POSTGRES_DB" \
  -v work_user="$POSTGRES_USER" \
  -v test_user="$TEST_USER" \
  -v test_password="$TEST_PASSWORD" <<'EOSQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE', :'test_user', :'test_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'test_user')\gexec

SELECT format('CREATE DATABASE %I OWNER %I', :'test_db', :'test_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'test_db')\gexec

SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', :'work_db')\gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'work_db', :'work_user')\gexec
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', :'test_db')\gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'test_db', :'test_user')\gexec
EOSQL
