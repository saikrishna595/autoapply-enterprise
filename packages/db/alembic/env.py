"""Async Alembic environment using MIGRATION_DATABASE_URL (owner role, direct)."""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from db import (
    Base,  # noqa: F401 - registers metadata via models import
    models,  # noqa: F401 - ensures all tables are loaded on Base.metadata
)
from db.config import ALLOWED_DB_SCHEMES, ROLE_NAME_PATTERN, normalize_asyncpg_url

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


class MigrationSettings(BaseSettings):
    """Minimal settings required to run Alembic migrations."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    migration_database_url: str = Field(..., repr=False)
    app_db_role: str = Field(..., min_length=1, max_length=63)
    discovery_db_role: str = "autoapply_discovery"
    matcher_db_role: str = "autoapply_matcher"
    worker_db_role: str = "autoapply_worker"

    @field_validator("app_db_role")
    @classmethod
    def validate_role(cls, value: str) -> str:
        if not ROLE_NAME_PATTERN.match(value):
            raise ValueError(
                f"APP_DB_ROLE must be a valid unquoted SQL identifier, got {value!r}."
            )
        return value

    @field_validator("migration_database_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        if not value.startswith(ALLOWED_DB_SCHEMES):
            raise ValueError(
                f"MIGRATION_DATABASE_URL must start with one of {ALLOWED_DB_SCHEMES}."
            )
        return value


def _load_migration_settings() -> MigrationSettings:
    settings = MigrationSettings()  # type: ignore[call-arg]
    # Expose APP_DB_ROLE via os.environ for migration scripts that read it directly.
    os.environ.setdefault("APP_DB_ROLE", settings.app_db_role)
    os.environ.setdefault("DISCOVERY_DB_ROLE", settings.discovery_db_role)
    os.environ.setdefault("MATCHER_DB_ROLE", settings.matcher_db_role)
    os.environ.setdefault("WORKER_DB_ROLE", settings.worker_db_role)
    return settings


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    settings = _load_migration_settings()
    url = normalize_asyncpg_url(settings.migration_database_url)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode using an async engine."""
    settings = _load_migration_settings()
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = normalize_asyncpg_url(settings.migration_database_url)

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args={
            "statement_cache_size": 0,
            "prepared_statement_cache_size": 0,
        },
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
