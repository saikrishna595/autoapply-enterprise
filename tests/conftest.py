"""Shared pytest fixtures for Phase 1A database tests.

Uses the owner connection (``MIGRATION_DATABASE_URL``) ONLY for setup, seeding,
and cleanup. Every security/RLS assertion runs through the least-privilege
application role (``DATABASE_URL``).
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from db import (
    Application,
    Job,
    Resume,
    Settings,
    User,
    UserQACache,
    build_engine,
    build_session_factory,
    get_settings,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = REPO_ROOT / "packages" / "db" / "alembic.ini"


def run_alembic(
    *args: str, env_overrides: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run Alembic CLI from repo root against the configured environment."""
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def replace_db_name(url: str, db_name: str) -> str:
    """Return a copy of a Postgres URL pointing at ``db_name``."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


def zero_vector(seed_value: float = 0.01) -> list[float]:
    """Return a deterministic 768-dim vector for pgvector tests."""
    vec = [0.0] * 768
    vec[0] = seed_value
    vec[1] = 1.0 - seed_value
    return vec


@pytest.fixture(scope="session")
def settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()


@pytest.fixture(scope="session")
def migrated_schema(settings: Settings) -> None:
    """Ensure the primary database is migrated to head before running DB tests."""
    result = run_alembic(
        "upgrade",
        "head",
        env_overrides={
            "MIGRATION_DATABASE_URL": settings.migration_database_url,
            "APP_DB_ROLE": settings.app_db_role,
        },
    )
    assert result.returncode == 0, (
        f"alembic upgrade head failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


@pytest.fixture(autouse=True)
def ensure_schema_migrated(request: pytest.FixtureRequest) -> None:
    """Unit tests run without a database. Integration tests still migrate first."""
    if request.node.get_closest_marker("unit") is None:
        request.getfixturevalue("migrated_schema")


@pytest_asyncio.fixture(scope="session")
async def owner_engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    """Owner-role engine used ONLY for seeding, setup, and cleanup."""
    engine = build_engine(
        settings.migration_database_url,
        poolclass=NullPool,
        disable_prepared_statements=True,
    )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(scope="session")
async def app_engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    """Runtime application-role engine (pooler-safe, RLS enforced)."""
    engine = build_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        disable_prepared_statements=True,
    )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def owner_session_factory(owner_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return build_session_factory(owner_engine)


@pytest.fixture(scope="session")
def app_session_factory(app_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return build_session_factory(app_engine)


@pytest.fixture(scope="session")
def db_role_name(settings: Settings) -> str:
    return make_url(settings.database_url).username or settings.app_db_role


@pytest_asyncio.fixture
async def seeded_tenants(
    owner_session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[dict[str, object]]:
    """Seed two isolated tenants (A and B) plus one global job using the owner role.

    Cleans up all seeded rows after the test completes.
    """
    suffix = uuid.uuid4().hex[:8]
    user_a_id = uuid.uuid4()
    user_b_id = uuid.uuid4()
    resume_a_id = uuid.uuid4()
    resume_b_id = uuid.uuid4()
    job_id = uuid.uuid4()
    app_a_id = uuid.uuid4()
    app_b_id = uuid.uuid4()
    qa_a_id = uuid.uuid4()
    qa_b_id = uuid.uuid4()

    async with owner_session_factory() as session:
        async with session.begin():
            # Owner connection still respects FORCE RLS unless tenant GUC is set.
            await session.execute(
                text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                {"tid": str(user_a_id)},
            )
            session.add(
                User(
                    id=user_a_id,
                    email=f"tenant-a-{suffix}@example.com",
                    full_name="Tenant A",
                    profile_json={"tenant": "A"},
                )
            )
            await session.flush()

            session.add(
                Job(
                    id=job_id,
                    ats="greenhouse",
                    external_id=f"gh-{suffix}",
                    company_slug="acme",
                    title="Staff Backend Engineer",
                    location="Remote",
                    url=f"https://boards.greenhouse.io/acme/jobs/{suffix}",
                    description="Build multi-tenant systems.",
                    raw_payload={"id": suffix},
                    content_hash=f"hash-{suffix}",
                    embedding=zero_vector(0.1),
                    embedding_model="test-model",
                )
            )
            await session.flush()

            session.add(
                Resume(
                    id=resume_a_id,
                    tenant_id=user_a_id,
                    s3_key=f"resumes/{user_a_id}/primary.pdf",
                    parsed_text="Tenant A resume text",
                    embedding=zero_vector(0.2),
                    embedding_model="test-model",
                    is_primary=True,
                )
            )
            await session.flush()

            session.add(
                Application(
                    id=app_a_id,
                    tenant_id=user_a_id,
                    job_id=job_id,
                    resume_id=resume_a_id,
                    status="queued",
                    match_score=0.91,
                    answers_json={"q": "a"},
                )
            )
            session.add(
                UserQACache(
                    id=qa_a_id,
                    tenant_id=user_a_id,
                    question_text="Work authorization?",
                    question_embedding=zero_vector(0.3),
                    answer_text="Tenant A secret answer",
                )
            )
            await session.flush()

            # Switch GUC to seed Tenant B
            await session.execute(
                text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                {"tid": str(user_b_id)},
            )
            session.add(
                User(
                    id=user_b_id,
                    email=f"tenant-b-{suffix}@example.com",
                    full_name="Tenant B",
                    profile_json={"tenant": "B"},
                )
            )
            await session.flush()
            session.add(
                Resume(
                    id=resume_b_id,
                    tenant_id=user_b_id,
                    s3_key=f"resumes/{user_b_id}/primary.pdf",
                    parsed_text="Tenant B resume text",
                    embedding=zero_vector(0.4),
                    embedding_model="test-model",
                    is_primary=True,
                )
            )
            await session.flush()
            session.add(
                Application(
                    id=app_b_id,
                    tenant_id=user_b_id,
                    job_id=job_id,
                    resume_id=resume_b_id,
                    status="queued",
                    match_score=0.77,
                    answers_json={"q": "b"},
                )
            )
            session.add(
                UserQACache(
                    id=qa_b_id,
                    tenant_id=user_b_id,
                    question_text="Salary expectation?",
                    question_embedding=zero_vector(0.5),
                    answer_text="Tenant B secret answer",
                )
            )

    try:
        yield {
            "suffix": suffix,
            "user_a_id": user_a_id,
            "user_b_id": user_b_id,
            "resume_a_id": resume_a_id,
            "resume_b_id": resume_b_id,
            "job_id": job_id,
            "app_a_id": app_a_id,
            "app_b_id": app_b_id,
            "qa_a_id": qa_a_id,
            "qa_b_id": qa_b_id,
        }
    finally:
        async with owner_session_factory() as session:
            async with session.begin():
                for tid in (user_a_id, user_b_id):
                    await session.execute(
                        text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                        {"tid": str(tid)},
                    )
                    await session.execute(
                        text("DELETE FROM users WHERE id = :tid"),
                        {"tid": tid},
                    )
                await session.execute(
                    text("DELETE FROM jobs WHERE id = :jid"),
                    {"jid": job_id},
                )
