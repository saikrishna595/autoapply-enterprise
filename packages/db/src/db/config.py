"""Environment-driven settings using pydantic-settings.

Settings are loaded lazily via ``get_settings()`` so importing ``db`` never
requires database environment variables to be present.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal

from pydantic import Field, RedisDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROLE_NAME_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
ALLOWED_DB_SCHEMES = ("postgresql+asyncpg://", "postgresql://", "postgres://")


class Settings(BaseSettings):
    """Application and database configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Runtime
    app_env: Literal["local", "staging", "production"] = "local"
    dry_run: bool = True
    log_level: str = "INFO"

    # Database role (created outside Alembic via infra/postgres-init or Supabase SQL Editor)
    app_db_role: str = Field(..., min_length=1, max_length=63)
    # Local bootstrap only; not required in staging/production.
    app_db_password: str | None = Field(default=None, repr=False)
    discovery_db_role: str = Field(default="autoapply_discovery", min_length=1, max_length=63)
    discovery_db_password: str | None = Field(default=None, repr=False)
    discovery_database_url: str | None = Field(default=None, repr=False)
    matcher_db_role: str = Field(default="autoapply_matcher", min_length=1, max_length=63)
    matcher_db_password: str | None = Field(default=None, repr=False)
    matcher_database_url: str | None = Field(default=None, repr=False)
    worker_db_role: str = Field(default="autoapply_worker", min_length=1, max_length=63)
    worker_db_password: str | None = Field(default=None, repr=False)
    worker_database_url: str | None = Field(default=None, repr=False)

    # Two distinct database URLs:
    # - MIGRATION_DATABASE_URL: owner role, direct connection, used by Alembic.
    # - DATABASE_URL: application role, pooled connection, used at runtime (RLS enforced).
    migration_database_url: str | None = Field(default=None, repr=False)
    database_url: str = Field(..., repr=False)

    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_echo: bool = False
    # Must stay True for Supabase transaction-mode pooling (PgBouncer / Supavisor).
    db_disable_prepared_statements: bool = True

    # Redis (accepts both redis:// and rediss:// for Upstash TLS)
    redis_url: RedisDsn = Field(default="redis://localhost:6379/0")  # type: ignore[assignment]

    # Object storage (MinIO locally / Cloudflare R2 in production)
    s3_endpoint_url: str | None = None
    s3_access_key_id: str | None = Field(default=None, repr=False)
    s3_secret_access_key: str | None = Field(default=None, repr=False)
    s3_region: str = "us-east-1"
    s3_bucket: str = "autoapply-assets"

    @field_validator("app_db_role", "discovery_db_role", "matcher_db_role", "worker_db_role")
    @classmethod
    def validate_app_db_role(cls, value: str) -> str:
        if not ROLE_NAME_PATTERN.match(value):
            raise ValueError(
                f"APP_DB_ROLE must be a valid unquoted SQL identifier "
                f"(matching {ROLE_NAME_PATTERN.pattern!r}), got {value!r}."
            )
        return value

    @field_validator(
        "migration_database_url",
        "database_url",
        "discovery_database_url",
        "matcher_database_url",
        "worker_database_url",
    )
    @classmethod
    def validate_database_url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(ALLOWED_DB_SCHEMES):
            raise ValueError(f"Database URL must start with one of {ALLOWED_DB_SCHEMES}.")
        return value


class DiscoverySettings(BaseSettings):
    """Runtime settings for the discovery worker, which only needs its own DB role."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    discovery_db_role: str = Field(default="autoapply_discovery", min_length=1, max_length=63)
    discovery_db_password: str | None = Field(default=None, repr=False)
    discovery_database_url: str = Field(repr=False)
    redis_url: RedisDsn = Field(default="redis://localhost:6379/0")  # type: ignore[assignment]
    db_disable_prepared_statements: bool = True

    @field_validator("discovery_db_role")
    @classmethod
    def validate_role(cls, value: str) -> str:
        if not ROLE_NAME_PATTERN.fullmatch(value):
            raise ValueError("Invalid DISCOVERY_DB_ROLE")
        return value

    @field_validator("discovery_database_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        if not value.startswith(ALLOWED_DB_SCHEMES):
            raise ValueError("Invalid DISCOVERY_DATABASE_URL")
        return value


def normalize_asyncpg_url(url: str) -> str:
    """Ensure a PostgreSQL URL uses the ``postgresql+asyncpg://`` SQLAlchemy driver."""
    if url.startswith("postgresql+asyncpg://"):
        return url
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://") :]
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://") :]
    raise ValueError(f"Unsupported PostgreSQL URL scheme: {url.split('://', 1)[0]}")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings loaded from the environment."""
    return Settings()  # type: ignore[call-arg]
