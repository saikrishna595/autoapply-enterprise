# autoapply-enterprise

Multi-tenant SaaS job discovery and auto-apply platform. Runs locally for \$0 via Docker Compose and moves to Supabase (Postgres + pgvector), Upstash Redis, Cloudflare R2, and Google Cloud Run through configuration changes only.

## Phase 1A + 1B Scope

- **Phase 1A**: `uv` workspace, Docker Compose, `pydantic-settings` config, `packages/db` (async SQLAlchemy 2.0, Alembic, RLS, least-privilege role bootstrap), and DB tests.
- **Phase 1B**: `packages/schemas`, `packages/queue` (`RedisQueueClient` over Redis Streams), `packages/storage` (`S3StorageClient` over boto3/MinIO/R2), `packages/llm` (Gemini Flash & embedding config stub), `apps/api` (FastAPI with auth guard, structured JSON logging, endpoints, multi-stage non-root `Dockerfile`), and Phase 1B tests.

```
.
├── apps/api/                # import: api (FastAPI service + Dockerfile)
├── services/
│   ├── discovery/           # import: discovery (placeholder)
│   ├── matcher/             # import: matcher (placeholder)
│   └── worker-apply/        # import: worker_apply (placeholder)
├── packages/
│   ├── db/                  # import: db (models, RLS helpers, settings, Alembic)
│   ├── schemas/             # import: schemas (Pydantic v2 events, profile, DTOs, Page)
│   ├── queue/               # import: autoapply_queue (Redis Streams; avoids stdlib queue shadow)
│   ├── storage/             # import: storage (S3/MinIO/R2 client via asyncio.to_thread)
│   └── llm/                 # import: llm (Gemini Flash + embedding config stub)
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

# 5. Run the API locally (dev header auth is only allowed with APP_ENV=local)
uv run uvicorn api.main:create_app --factory --host 0.0.0.0 --port 8000

# 6. Run all tests (Phase 1A + 1B; owner role only for seeding, app role for assertions)
uv run pytest
```

### Build & Run API Container

For the full local stack, run from the repository root after creating `.env`:

```bash
docker compose --env-file .env -f infra/docker-compose.yml up -d postgres redis minio minio-init
uv run alembic -c packages/db/alembic.ini upgrade head
docker compose --env-file .env -f infra/docker-compose.yml up -d --build
docker compose --env-file .env -f infra/docker-compose.yml exec -T api python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/ready').read().decode())"
```

The API uses the application database role and Compose service names. Migrations run separately with the owner connection. The readiness probe checks PostgreSQL and Redis connectivity. The API port defaults to 8000 on the host and can be changed with `API_PORT`.

For a standalone image:

```bash
docker build -f apps/api/Dockerfile -t autoapply-api:local .
```

> **Note on MinIO image**: Upstream `minio/minio` was removed from Docker Hub, so `infra/docker-compose.yml` uses the maintained `ghcr.io/coollabsio/minio:latest` mirror for both `minio` and `minio-init`, with `mc ready local` as the healthcheck.

## Redis Streams Commands Used (Upstash Verification)

`packages/queue` (`RedisQueueClient`) relies exclusively on these Redis commands (all documented as supported by Upstash Redis):

| Command | Purpose |
| --- | --- |
| `XGROUP CREATE <stream> <group> <id> MKSTREAM` | Idempotent consumer group creation (tolerates `BUSYGROUP`) |
| `XADD` | Publish event envelopes and dead-letter entries to `<stream>.dlq` |
| `XADD ... MAXLEN ~ N` | Optional approximate stream trimming |
| `XREADGROUP` | Read new messages for a consumer without auto-ack |
| `XAUTOCLAIM` | Reclaim stale pending messages after `min_idle_ms` |
| `XPENDING` | Read `times_delivered` count to enforce `max_retries` |
| `XACK` | Acknowledge messages after successful processing or DLQ transfer |
| `PING` | Readiness probe (`GET /ready`) |

Both `redis://` and `rediss://` URLs are supported; TLS certificate verification is **never** disabled. Event deduplication by `event_id` is deferred to Phase 2 — consumers must tolerate at-least-once redelivery.

## Discovery

Set the three `DISCOVERY_*` values from `.env.example` in your local `.env`.
For an existing Postgres volume, recreate the container to load its environment,
then run the idempotent role bootstrap without removing the volume.

```bash
docker compose --env-file .env -f infra/docker-compose.yml up -d postgres && docker compose --env-file .env -f infra/docker-compose.yml exec -T postgres bash /docker-entrypoint-initdb.d/02-create-discovery-role.sh
uv run alembic -c packages/db/alembic.ini upgrade head
uv run python -m discovery.run --max-events 200
uv run ruff check .
uv run pytest
```

Run discovery from the repository root. Use `--companies` to select a different
board list and `--concurrency` to change the default of four simultaneous polls.
The discovery role has access to jobs only. Migration 0002 marks existing jobs
as published. New jobs remain pending until Redis accepts their event.

`job.discovered` uses schema version 2 and includes the title in place of the
previous content hash. Consumers must tolerate redelivery if a process crashes
after Redis accepts an event and before Postgres records publication. The event
ID is the job ID and remains stable across retries. Stream trimming is optional
and can remove messages before consumers read them, so discovery leaves it off.

## API Endpoints & Safety (Phase 1B)

| Method & Path | Auth | Notes |
| --- | --- | --- |
| `GET /health` | None | Liveness probe (`{"status": "ok"}`) |
| `GET /ready` | None | Readiness probe (Postgres `SELECT 1` + Redis `PING`) |
| `POST /users` | Dev-only | Calls `db.create_user`; returns `403` outside `APP_ENV=local` |
| `GET /me` | Required | Current tenant's user row via `tenant_session` |
| `POST /resumes` | Required | Validates `application/pdf`, size limit, `%PDF-` magic bytes; stores under `tenants/<tenant_id>/resumes/<uuid>.pdf` (ignores client filename) |
| `GET /resumes` | Required | Paginated tenant-scoped resumes (`page_size <= MAX_PAGE_SIZE`) |
| `GET /jobs` | Required | Paginated global jobs (`page_size <= MAX_PAGE_SIZE`, `SELECT` only) |
| `GET /applications` | Required | Paginated tenant-scoped applications (`page_size <= MAX_PAGE_SIZE`) |

- `DevHeaderAuth` (`X-Tenant-Id`) is **off by default** in code and refuses to start if `DEV_AUTH_ENABLED=true` when `APP_ENV != local`.
- `SupabaseJWTAuth` is a stub documenting signature, issuer, audience, expiry, and claim extraction verification.
- Logs are single-line JSON with `request_id` and `tenant_id` on every record; sensitive keys (`profile_json`, `answers_json`, `answers`, `parsed_text`, resume bytes, secrets) are scrubbed.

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

## Matcher

Bootstrap the matcher role after recreating the local Postgres container with
its updated environment, then migrate to head. Run the consumer with
`uv run python -m matcher.run`. Set `GEMINI_API_KEY` to enable scoring.
`--max-scores N` finishes the current message before stopping.

The matcher requires at least one whole word or phrase match in the title for
`target_roles`, or in the title or description for `keywords`. It rejects
titles containing any `exclude_keywords`. When `preferred_locations` is set,
the location must match a preferred location or contain “remote” with
`remote_ok` enabled. Matching ignores case.
