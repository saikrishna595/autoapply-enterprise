"""Async SQLAlchemy engine, pooler-safe session helpers, and dev-only user creation."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import Pool

from db.config import normalize_asyncpg_url
from db.models import User


def build_engine(
    database_url: str,
    *,
    pool_size: int = 5,
    max_overflow: int = 10,
    echo: bool = False,
    disable_prepared_statements: bool = True,
    poolclass: type[Pool] | None = None,
) -> AsyncEngine:
    """Create an async SQLAlchemy engine configured for asyncpg.

    When ``disable_prepared_statements`` is True (default), asyncpg statement
    and prepared-statement caches are disabled so the engine works safely with
    Supabase transaction-mode connection pooling (PgBouncer / Supavisor).
    """
    async_url = normalize_asyncpg_url(database_url)
    connect_args: dict[str, Any] = {}
    if disable_prepared_statements:
        connect_args["statement_cache_size"] = 0
        connect_args["prepared_statement_cache_size"] = 0

    engine_kwargs: dict[str, Any] = {
        "echo": echo,
        "pool_pre_ping": True,
        "connect_args": connect_args,
    }
    if poolclass is not None:
        engine_kwargs["poolclass"] = poolclass
    else:
        engine_kwargs["pool_size"] = pool_size
        engine_kwargs["max_overflow"] = max_overflow

    return create_async_engine(async_url, **engine_kwargs)


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory with ``expire_on_commit=False``."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@asynccontextmanager
async def tenant_session(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID | str,
) -> AsyncIterator[AsyncSession]:
    """Yield an AsyncSession bound to a single tenant inside a transaction.

    Uses ``set_config('app.current_tenant_id', :tenant_id, true)`` with a bound
    parameter and ``is_local=true`` so the setting is scoped strictly to the
    current transaction and cannot leak across pooled connections.
    """
    tenant_uuid = tenant_id if isinstance(tenant_id, uuid.UUID) else uuid.UUID(str(tenant_id))

    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                text("SELECT set_config('app.current_tenant_id', :tenant_id, true)"),
                {"tenant_id": str(tenant_uuid)},
            )
            yield session


async def create_user(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    email: str,
    full_name: str,
    profile_json: dict[str, Any] | None = None,
    user_id: uuid.UUID | None = None,
) -> User:
    """DEV-ONLY helper to create a user row under RLS.

    Generates the UUID in Python, sets ``app.current_tenant_id`` to that UUID
    inside the transaction, and inserts the row so it passes the ``users``
    ``WITH CHECK (id = current_tenant_id)`` policy.

    In production, user rows are created/synced from Supabase Auth rather than
    via this helper.
    """
    new_user_id = user_id or uuid.uuid4()
    async with tenant_session(session_factory, new_user_id) as session:
        user = User(
            id=new_user_id,
            email=email,
            full_name=full_name,
            profile_json=dict(profile_json) if profile_json is not None else {},
        )
        session.add(user)
        await session.flush()
        await session.refresh(user)
    return user
