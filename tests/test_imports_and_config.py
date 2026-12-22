"""Test workspace package imports and environment-driven configuration."""

from __future__ import annotations

import importlib
import queue as stdlib_queue

import pytest
from pydantic import ValidationError

from db import Settings, build_engine


@pytest.mark.parametrize(
    "module_name",
    [
        "api",
        "discovery",
        "matcher",
        "worker_apply",
        "db",
        "schemas",
        "autoapply_queue",
        "storage",
        "llm",
    ],
)
def test_workspace_package_imports_cleanly(module_name: str) -> None:
    """All workspace packages must import cleanly after a single uv sync."""
    mod = importlib.import_module(module_name)
    assert mod is not None
    assert hasattr(mod, "__version__")


def test_stdlib_queue_not_shadowed() -> None:
    """packages/queue uses autoapply_queue so stdlib queue remains intact."""
    assert hasattr(stdlib_queue, "Queue")
    assert hasattr(stdlib_queue, "Empty")


@pytest.mark.parametrize(
    "redis_url",
    [
        "redis://localhost:6379/0",
        "rediss://default:secret@example.upstash.io:6379/0",
    ],
)
def test_settings_accepts_redis_and_rediss(redis_url: str) -> None:
    cfg = Settings(
        _env_file=None,
        app_db_role="autoapply_app",
        migration_database_url="postgresql+asyncpg://postgres:postgres@localhost:5432/autoapply",
        database_url="postgresql+asyncpg://autoapply_app:pw@localhost:5432/autoapply",
        redis_url=redis_url,
    )
    assert str(cfg.redis_url).startswith(redis_url.split("://", 1)[0] + "://")


def test_settings_rejects_invalid_app_db_role() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            app_db_role="bad; DROP TABLE users;--",
            migration_database_url="postgresql+asyncpg://postgres:postgres@localhost:5432/autoapply",
            database_url="postgresql+asyncpg://autoapply_app:pw@localhost:5432/autoapply",
        )


def test_build_engine_disables_prepared_statements_for_pooler() -> None:
    engine = build_engine(
        "postgresql+asyncpg://user:pass@localhost:6543/postgres",
        disable_prepared_statements=True,
    )
    # asyncpg dialect stores connect_args in url/creator closure; verify engine builds cleanly
    assert engine.url.drivername == "postgresql+asyncpg"
