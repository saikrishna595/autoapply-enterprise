# autoapply-enterprise

Multi-tenant SaaS job discovery and auto-apply platform. Runs locally for \$0 via Docker Compose and moves to Supabase (Postgres + pgvector), Upstash Redis, Cloudflare R2, and Google Cloud Run through configuration changes only.

## Phase 1A Scope

This phase contains the `uv` workspace foundation, Docker Compose infrastructure, `pydantic-settings` configuration, the database package (`packages/db`), and database/RLS tests. All other packages and services are importable placeholders.

```
.
├── apps/api/                # import: api (placeholder)
├── services/
│   ├── discovery/           # import: discovery (placeholder)
│   ├── matcher/             # import: matcher (placeholder)
│   └── worker-apply/        # import: worker_apply (placeholder)
├── packages/
│   ├── db/                  # import: db (models, RLS helpers, settings, Alembic)
│   ├── schemas/             # import: schemas (placeholder)
│   ├── queue/               # import: autoapply_queue (placeholder; avoids stdlib queue shadow)
│   ├── storage/             # import: storage (placeholder)
│   └── llm/                 # import: llm (placeholder)
├── infra/
│   ├── docker-compose.yml   # pgvector:pg16, redis:7-alpine, minio + bucket init
│   └── postgres-init/
│       └── 01-create-app-role.sh
├── tests/                   # pytest suite against the Compose stack
├── pyproject.toml           # uv workspace root (Python 3.12)
└── .env.example             # DRY_RUN=true, APP_ENV=local
```

## Quickstart (Local)

```bash
# 1. Install dependencies and all workspace members in one command
uv sync --python 3.12

# 2. Create local env file
cp .env.example .env

# 3. Boot Postgres (pgvector), Redis (AOF), and MinIO (+ autoapply-assets bucket init)
docker compose -f infra/docker-compose.yml up -d

# 4. Run database migrations (owner role, direct connection)
uv run alembic -c packages/db/alembic.ini upgrade head

# 5. Run tests (owner role only for seeding; app role for all assertions)
uv run pytest
```

> **Note on MinIO image**: Upstream `minio/minio` was removed from Docker Hub, so `infra/docker-compose.yml` uses the maintained `ghcr.io/coollabsio/minio:latest` mirror for both `minio` and `minio-init`, with `mc ready local` as the healthcheck.

## Database Role Bootstrap & Supabase

Role creation and passwords are **never** placed in Alembic migrations.

### Local (Docker Compose)

`infra/postgres-init/01-create-app-role.sh` creates the role named by `APP_DB_ROLE` with:

`LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION`

- It is idempotent and reads `APP_DB_PASSWORD` from the container environment.
- PostgreSQL entrypoint init scripts run **only on a fresh data volume**. To re-run initialization from scratch:

```bash
docker compose -f infra/docker-compose.yml down -v
docker compose -f infra/docker-compose.yml up -d
```

### Production (Supabase / Managed Postgres)

1. Run the following **once** in the Supabase SQL Editor (substitute a strong password from your secret manager):

```sql
CREATE ROLE autoapply_app
  WITH LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION
  PASSWORD '<strong-random-password>';

GRANT CONNECT ON DATABASE postgres TO autoapply_app;
GRANT USAGE ON SCHEMA public TO autoapply_app;
```

2. Run Alembic migrations using the **direct owner connection** (`MIGRATION_DATABASE_URL`) and `APP_DB_ROLE=autoapply_app`:

```bash
APP_DB_ROLE=autoapply_app \
MIGRATION_DATABASE_URL="postgresql+asyncpg://<owner>:<password>@db.<project>.supabase.co:5432/postgres" \
uv run alembic -c packages/db/alembic.ini upgrade head
```

If `APP_DB_ROLE` does not exist, the migration fails immediately with a clear error message.

3. Configure runtime services with the **pooled transaction-mode URL** (`DATABASE_URL`, port `6543`) using `autoapply_app`, keeping `DB_DISABLE_PREPARED_STATEMENTS=true`.

## Tenancy & Integrity Notes

- **Phase 1 tenancy**: `tenant == user`. Every tenant-scoped table (`resumes`, `applications`, `user_qa_cache`) stores `tenant_id` referencing `users.id`.
- **RLS**: `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY` are enabled on `users`, `resumes`, `applications`, and `user_qa_cache` with `USING` and `WITH CHECK` policies comparing against `NULLIF(current_setting('app.current_tenant_id', true), '')::uuid`. `users` compares `id`.
- **Global `jobs` table**: No RLS. The runtime application role has `SELECT` only (`INSERT`, `UPDATE`, `DELETE`, `TRUNCATE` are revoked).
- **Transaction-scoped tenant helper**: `db.tenant_session()` opens a transaction and calls `set_config('app.current_tenant_id', :tenant_id, true)` with a bound parameter so tenant context cannot leak across pooled connections.
- **`create_user()`**: Dev-only helper in `db` that generates the UUID in Python and sets `app.current_tenant_id` inside the transaction before inserting so it passes `WITH CHECK`. In production, users come from Supabase Auth.
- **Foreign key `ON DELETE` behavior**:
  - `resumes.tenant_id -> users.id`: `ON DELETE CASCADE`
  - `applications.tenant_id -> users.id`: `ON DELETE CASCADE`
  - `applications.job_id -> jobs.id`: `ON DELETE RESTRICT`
  - `applications.(tenant_id, resume_id) -> resumes.(tenant_id, id)`: `ON DELETE NO ACTION` (prevents deleting a resume still referenced by an application while allowing a `DELETE FROM users` cascade to succeed cleanly)
  - `user_qa_cache.tenant_id -> users.id`: `ON DELETE CASCADE`

## Configuration Portability

| Concern | Local (`APP_ENV=local`) | Production |
| --- | --- | --- |
| Postgres + pgvector | `pgvector/pgvector:pg16` | Supabase (Postgres + pgvector) |
| Redis | `redis://localhost:6379/0` | Upstash (`rediss://...`) |
| Object Storage | MinIO (`http://localhost:9000`) | Cloudflare R2 (`S3_ENDPOINT_URL`) |
| Compute | Local processes | Google Cloud Run |
