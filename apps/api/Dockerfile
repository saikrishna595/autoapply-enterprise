# syntax=docker/dockerfile:1

# --- Stage 1: build virtual environment using uv ---
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Copy workspace metadata and member sources needed to resolve and install autoapply-api.
COPY pyproject.toml uv.lock ./
COPY apps/api ./apps/api
COPY packages/db ./packages/db
COPY packages/schemas ./packages/schemas
COPY packages/queue ./packages/queue
COPY packages/storage ./packages/storage
COPY packages/llm ./packages/llm
COPY services/discovery ./services/discovery
COPY services/matcher ./services/matcher
COPY services/worker-apply ./services/worker-apply

RUN uv sync --frozen --no-dev --package autoapply-api

# --- Stage 2: minimal non-root runtime image ---
FROM python:3.12-slim AS runtime

RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder --chown=appuser:appgroup /app/.venv /app/.venv
COPY --from=builder --chown=appuser:appgroup /app/apps/api/src /app/apps/api/src
COPY --from=builder --chown=appuser:appgroup /app/packages/db/src /app/packages/db/src
COPY --from=builder --chown=appuser:appgroup /app/packages/schemas/src /app/packages/schemas/src
COPY --from=builder --chown=appuser:appgroup /app/packages/queue/src /app/packages/queue/src
COPY --from=builder --chown=appuser:appgroup /app/packages/storage/src /app/packages/storage/src

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER appuser

EXPOSE 8000

# Runtime MUST receive the least-privilege application-role DATABASE_URL (never MIGRATION_DATABASE_URL).
CMD ["uvicorn", "api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
