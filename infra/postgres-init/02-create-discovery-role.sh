#!/usr/bin/env bash
set -euo pipefail

: "${DISCOVERY_DB_ROLE:?DISCOVERY_DB_ROLE must be set}"
: "${DISCOVERY_DB_PASSWORD:?DISCOVERY_DB_PASSWORD must be set}"
: "${APP_DB_ROLE:?APP_DB_ROLE must be set}"
: "${POSTGRES_USER:?POSTGRES_USER must be set}"
: "${POSTGRES_DB:?POSTGRES_DB must be set}"

if [[ ! "${DISCOVERY_DB_ROLE}" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || (( ${#DISCOVERY_DB_ROLE} > 63 )); then
  echo "Invalid DISCOVERY_DB_ROLE identifier" >&2
  exit 1
fi
if [[ "${DISCOVERY_DB_ROLE}" == "${APP_DB_ROLE}" || "${DISCOVERY_DB_ROLE}" == "${POSTGRES_USER}" ]]; then
  echo "Discovery role must differ from application and owner roles" >&2
  exit 1
fi

psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER}" --dbname "${POSTGRES_DB}" \
  -v discovery_role="${DISCOVERY_DB_ROLE}" -v discovery_password="${DISCOVERY_DB_PASSWORD}" <<'SQL'
SELECT CASE
  WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'discovery_role') THEN
    format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION PASSWORD %L',
      :'discovery_role', :'discovery_password')
  ELSE
    format('CREATE ROLE %I WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION PASSWORD %L',
      :'discovery_role', :'discovery_password')
END AS stmt \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'discovery_role') \gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'discovery_role') \gexec
SQL
