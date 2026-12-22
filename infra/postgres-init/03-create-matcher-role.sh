#!/usr/bin/env bash
set -euo pipefail
: "${MATCHER_DB_ROLE:?}" "${MATCHER_DB_PASSWORD:?}" "${POSTGRES_USER:?}" "${POSTGRES_DB:?}"
if [[ ! "${MATCHER_DB_ROLE}" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || (( ${#MATCHER_DB_ROLE} > 63 )); then
  echo "Invalid MATCHER_DB_ROLE" >&2
  exit 1
fi
if [[ "${MATCHER_DB_ROLE}" == "${POSTGRES_USER}" || "${MATCHER_DB_ROLE}" == "${APP_DB_ROLE:-}" || "${MATCHER_DB_ROLE}" == "${DISCOVERY_DB_ROLE:-}" ]]; then
  echo "Matcher role must be distinct" >&2
  exit 1
fi
psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER}" --dbname "${POSTGRES_DB}" \
  -v role_name="${MATCHER_DB_ROLE}" -v role_password="${MATCHER_DB_PASSWORD}" <<'SQL'
SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'role_name') THEN
  format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION PASSWORD %L', :'role_name', :'role_password')
ELSE
  format('CREATE ROLE %I WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION PASSWORD %L', :'role_name', :'role_password')
END \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'role_name') \gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'role_name') \gexec
SQL
