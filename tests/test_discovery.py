"""Discovery integration tests using an isolated database and mocked ATS responses."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from conftest import replace_db_name, run_alembic
from db import DiscoverySettings, Job, build_engine, build_session_factory
from discovery.boards import Company, content_hash, parse_board
from discovery.poller import poll_boards
from discovery.store import STREAM, publish_pending, upsert_jobs


@pytest_asyncio.fixture(scope="module")
async def discovery_db(settings):
    name = f"autoapply_discovery_test_{uuid.uuid4().hex[:10]}"
    owner_url = settings.migration_database_url
    admin = build_engine(replace_db_name(owner_url, "postgres"), poolclass=NullPool)
    owner = build_engine(replace_db_name(owner_url, name), poolclass=NullPool)
    worker_url = make_url(DiscoverySettings().discovery_database_url).set(database=name)
    worker = build_engine(worker_url.render_as_string(hide_password=False), poolclass=NullPool)
    app = build_engine(replace_db_name(settings.database_url, name), poolclass=NullPool)
    async with admin.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        result = run_alembic(
            "upgrade",
            "head",
            env_overrides={
                "MIGRATION_DATABASE_URL": replace_db_name(owner_url, name),
                "APP_DB_ROLE": settings.app_db_role,
                "DISCOVERY_DB_ROLE": DiscoverySettings().discovery_db_role,
            },
        )
        assert result.returncode == 0, result.stderr
        yield build_session_factory(worker), owner, worker, app
    finally:
        await worker.dispose()
        await app.dispose()
        await owner.dispose()
        async with admin.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text(f'DROP DATABASE "{name}"'))
        await admin.dispose()


@pytest_asyncio.fixture
async def clean_discovery(discovery_db):
    factory, owner, worker, app = discovery_db
    async with owner.begin() as conn:
        await conn.execute(text("DELETE FROM jobs"))
    yield factory, owner, worker, app
    async with owner.begin() as conn:
        await conn.execute(text("DELETE FROM jobs"))


COMPANIES = [
    Company(ats="greenhouse", slug="gh"),
    Company(ats="lever", slug="lv"),
    Company(ats="ashby", slug="ab"),
]

BOARDS = {
    "gh": {
        "jobs": [
            {
                "id": 1,
                "title": "Engineer",
                "location": {"name": "Remote"},
                "content": "&lt;p&gt;Build &amp;amp; ship&lt;/p&gt;",
                "absolute_url": "https://example.com/1",
            }
        ]
    },
    "lv": [
        {
            "id": "2",
            "text": "Designer",
            "categories": {"location": "NY"},
            "description": "<p>Design</p>",
            "hostedUrl": "https://example.com/2",
        }
    ],
    "ab": {
        "jobs": [
            {
                "id": "3",
                "title": "Analyst",
                "location": "SF",
                "descriptionPlain": "Analyze",
                "jobUrl": "https://example.com/3",
            }
        ]
    },
}


class RecordingQueue:
    def __init__(self, fail=False):
        self.events = []
        self.fail = fail

    async def publish(self, stream, event):
        assert stream == STREAM
        if self.fail:
            raise RuntimeError("publish failed")
        self.events.append(event)
        return str(event.event_id)


def postings():
    return [p for company in COMPANIES for p in parse_board(company, BOARDS[company.slug])]


@pytest.mark.parametrize("failure", [404, 500])
async def test_poll_upsert_and_repeat(clean_discovery, failure):
    factory, *_ = clean_discovery
    calls = Counter()

    def handler(request):
        assert "discovery" in request.headers["User-Agent"]
        parts = request.url.path.split("/")
        slug = parts[-2] if request.url.host == "boards-api.greenhouse.io" else parts[-1]
        calls[slug] += 1
        if slug == "broken":
            return httpx.Response(failure)
        return httpx.Response(200, json=BOARDS[slug])

    async def no_sleep(_):
        pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows, failures = await poll_boards(
            [*COMPANIES, Company(ats="lever", slug="broken")], client, sleep=no_sleep
        )
    assert failures == 1
    assert calls["broken"] == (4 if failure == 500 else 1)
    counts = await upsert_jobs(factory, rows)
    assert (counts.inserted, counts.updated, counts.unchanged) == (3, 0, 0)
    queue = RecordingQueue()
    assert await publish_pending(factory, queue) == (3, 0)
    counts = await upsert_jobs(factory, rows)
    assert (counts.inserted, counts.updated, counts.unchanged) == (0, 0, 3)
    assert await publish_pending(factory, queue) == (0, 0)
    changed = dict(BOARDS["lv"][0], text="Senior Designer")
    counts = await upsert_jobs(factory, parse_board(COMPANIES[1], [changed]))
    assert (counts.inserted, counts.updated, counts.unchanged) == (0, 1, 0)
    assert await publish_pending(factory, queue) == (0, 0)
    assert len(queue.events) == 3


@pytest.mark.unit
def test_hash_normalization():
    assert content_hash(" Engineer ", "New  York", "<p>R&amp;D</p>") == content_hash(
        "Engineer", "New York", "R&#38;D"
    )


@pytest.mark.unit
async def test_retry_after_and_bad_json():
    delays = []
    calls = 0

    def handler(_):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, content=b"invalid json")

    async def record(delay):
        delays.append(delay)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows, failures = await poll_boards([COMPANIES[0]], client, sleep=record)
    assert rows == [] and failures == 1 and delays == [3]


async def test_failed_publish_and_cap(clean_discovery):
    factory, *_ = clean_discovery
    await upsert_jobs(factory, postings())
    assert await publish_pending(factory, RecordingQueue(fail=True)) == (0, 3)
    async with factory() as session:
        assert (
            len(
                (await session.execute(select(Job).where(Job.event_published_at.is_(None))))
                .scalars()
                .all()
            )
            == 3
        )
    queue = RecordingQueue()
    assert await publish_pending(factory, queue, max_events=2) == (2, 0)
    assert await publish_pending(factory, queue, max_events=2) == (1, 0)
    assert len({event.payload.job_id for event in queue.events}) == 3
    assert set(queue.events[0].payload.model_dump()) == {
        "job_id",
        "ats",
        "external_id",
        "company_slug",
        "title",
    }


async def test_overlapping_publishers(clean_discovery):
    factory, *_ = clean_discovery
    await upsert_jobs(factory, postings())
    entered, release = asyncio.Event(), asyncio.Event()

    class BlockingQueue(RecordingQueue):
        async def publish(self, stream, event):
            entered.set()
            await release.wait()
            return await super().publish(stream, event)

    first, second = BlockingQueue(), RecordingQueue()
    task = asyncio.create_task(publish_pending(factory, first))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        assert await asyncio.wait_for(publish_pending(factory, second), timeout=10) == (0, 0)
    finally:
        release.set()
        await task
    assert len(first.events) == 3
    assert not second.events


async def test_role_permissions(clean_discovery):
    factory, _, worker, app = clean_discovery
    await upsert_jobs(factory, postings())
    async with worker.begin() as conn:
        role = (
            await conn.execute(
                text(
                    "SELECT rolsuper, rolbypassrls, rolcreaterole FROM pg_roles "
                    "WHERE rolname=current_user"
                )
            )
        ).one()
        assert tuple(role) == (False, False, False)
        await conn.execute(text("UPDATE jobs SET title = title"))
    for table in ("users", "resumes", "applications", "user_qa_cache"):
        with pytest.raises(DBAPIError):
            async with worker.begin() as conn:
                await conn.execute(text(f"SELECT * FROM {table}"))
    for statement in ("UPDATE jobs SET title = title", "INSERT INTO jobs (title) VALUES ('x')"):
        with pytest.raises(DBAPIError):
            async with app.begin() as conn:
                await conn.execute(text(statement))
