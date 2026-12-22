#!/usr/bin/env bash
set -euo pipefail

# Idempotently bootstrap the least-privilege runtime application DB role.
# Runs ONLY on a fresh PostgreSQL data volume (docker compose down -v to re-run).
# On Supabase / managed Postgres, create this role once via the SQL Editor instead;
# never place role passwords in Alembic migrations.

: "${APP_DB_ROLE:?APP_DB_ROLE must be set}"
: "${APP_DB_PASSWORD:?APP_DB_PASSWORD must be set}"
: "${POSTGRES_USER:?POSTGRES_USER must be set}"
: "${POSTGRES_DB:?POSTGRES_DB must be set}"

if [[ ! "${APP_DB_ROLE}" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
  echo "Invalid APP_DB_ROLE identifier: ${APP_DB_ROLE}" >&2
  exit 1
fi

echo "Bootstrapping application role '${APP_DB_ROLE}' in database '${POSTGRES_DB}'..."

psql -v ON_ERROR_STOP=1 \
  --username "${POSTGRES_USER}" \
  --dbname "${POSTGRES_DB}" \
  -v app_role="${APP_DB_ROLE}" \
  -v app_password="${APP_DB_PASSWORD}" <<'SQL'
SELECT CASE
  WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role') THEN
    format(
      'ALTER ROLE %I WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION PASSWORD %L',
      :'app_role',
      :'app_password'
    )
  ELSE
    format(
      'CREATE ROLE %I WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION PASSWORD %L',
      :'app_role',
      :'app_password'
    )
END AS stmt \gexec

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'app_role') \gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'app_role') \gexec
SQL

echo "Application role '${APP_DB_ROLE}' is ready."
