"""Matcher and Gemini tests. No provider calls are made."""

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from conftest import replace_db_name, run_alembic
from db import Application, Job, Resume, build_engine, build_session_factory, create_user
from db.models import ProcessedEvent
from llm import GeminiFlashClient, MatchResult, MissingLLMKeyError, TransientLLMError
from matcher.handler import handle_event, prefilter
from schemas import JobDiscoveredEvent, JobDiscoveredPayload, UserProfile


@pytest_asyncio.fixture(scope="module")
async def matcher_db(settings):
    name = f"matcher_test_{uuid.uuid4().hex[:10]}"
    admin = build_engine(
        replace_db_name(settings.migration_database_url, "postgres"), poolclass=NullPool
    )
    owner = build_engine(replace_db_name(settings.migration_database_url, name), poolclass=NullPool)
    matcher_url = make_url(settings.matcher_database_url).set(database=name)
    matcher = build_engine(matcher_url.render_as_string(hide_password=False), poolclass=NullPool)
    app = build_engine(replace_db_name(settings.database_url, name), poolclass=NullPool)
    async with admin.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        result = run_alembic(
            "upgrade",
            "head",
            env_overrides={
                "MIGRATION_DATABASE_URL": replace_db_name(settings.migration_database_url, name),
                "APP_DB_ROLE": settings.app_db_role,
                "MATCHER_DB_ROLE": settings.matcher_db_role,
            },
        )
        assert result.returncode == 0, result.stderr
        yield owner, matcher, app
    finally:
        await owner.dispose()
        await matcher.dispose()
        await app.dispose()
        async with admin.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text(f'DROP DATABASE "{name}"'))
        await admin.dispose()


@pytest_asyncio.fixture
async def match_data(matcher_db):
    owner, matcher, app = matcher_db
    factory = build_session_factory(owner)
    async with owner.begin() as conn:
        await conn.execute(text("TRUNCATE users, jobs, processed_events CASCADE"))
    ids = []
    for name, profile, primary in [
        ("a", {"target_roles": ["Engineer"], "headline": "A private"}, True),
        ("b", {"keywords": ["Python"], "headline": "B private"}, True),
        ("c", {"target_roles": ["Designer"]}, True),
        ("d", {"target_roles": ["Engineer"]}, False),
    ]:
        user = await create_user(
            factory, email=f"{name}@example.com", full_name=name, profile_json=profile
        )
        ids.append(user.id)
        from db import tenant_session

        async with tenant_session(factory, user.id) as session:
            session.add(
                Resume(
                    tenant_id=user.id,
                    s3_key=f"{name}.pdf",
                    parsed_text=f"Resume {name}",
                    is_primary=primary,
                )
            )
    async with factory.begin() as session:
        job = Job(
            ats="greenhouse",
            external_id="test",
            company_slug="test",
            title="Engineer",
            location="Remote",
            description="Python",
            url="https://example.com",
            content_hash="hash",
        )
        session.add(job)
        await session.flush()
        job_id = job.id
    event = JobDiscoveredEvent(
        payload=JobDiscoveredPayload(
            job_id=job_id,
            ats="greenhouse",
            external_id="test",
            company_slug="test",
            title="Engineer",
        )
    )
    return build_session_factory(matcher), event, ids, app, matcher


class FakeLLM:
    def __init__(self, fail_at=None):
        self.calls = []
        self.fail_at = fail_at

    async def score_job(self, resume, profile, title, description):
        self.calls.append((resume, profile.headline))
        if len(self.calls) == self.fail_at:
            raise TransientLLMError("temporary")
        return MatchResult(
            match_score=90 if resume.endswith("a") else 60, should_apply=True, reason="private"
        )


class FakeQueue:
    def __init__(self):
        self.events = []

    async def publish(self, stream, event):
        assert stream == "applications.queued"
        self.events.append(event)


async def test_matcher_redelivery_and_isolation(match_data, matcher_db):
    factory, event, ids, app, matcher = match_data
    llm, queue = FakeLLM(fail_at=2), FakeQueue()
    with pytest.raises(TransientLLMError):
        await handle_event(event, factory, llm, queue)
    llm.fail_at = None
    await handle_event(event, factory, llm, queue)
    assert len(llm.calls) == 3
    assert all(
        (resume, headline) in {("Resume a", "A private"), ("Resume b", "B private")}
        for resume, headline in llm.calls
    )
    assert len(queue.events) == 1
    async with factory() as session:
        assert await session.get(ProcessedEvent, ("matcher", event.event_id))
    await handle_event(event, factory, llm, queue)
    assert len(llm.calls) == 3
    from db import tenant_session

    for idx in range(4):
        async with tenant_session(factory, ids[idx]) as session:
            rows = (await session.execute(select(Application))).scalars().all()
            assert [row.status for row in rows] == (
                ["queued"] if idx == 0 else ["skipped"] if idx == 1 else []
            )
    async with matcher_db[0].begin() as conn:
        await conn.execute(text("DELETE FROM processed_events"))
    await handle_event(event, factory, llm, queue)
    assert len(llm.calls) == 3 and len(queue.events) == 1


async def test_enumeration_permissions(match_data):
    factory, event, ids, app, matcher = match_data
    async with matcher.connect() as conn:
        found = (await conn.execute(text("SELECT * FROM list_active_tenant_ids()"))).scalars().all()
        assert set(found) == set(ids)
        assert (await conn.execute(text("SELECT count(*) FROM users"))).scalar_one() == 0
    with pytest.raises(DBAPIError):
        async with app.begin() as conn:
            await conn.execute(text("SELECT * FROM list_active_tenant_ids()"))


@pytest.mark.unit
def test_prefilter_rules():
    assert not prefilter(UserProfile(), "Engineer", "Remote", "Python")
    profile = UserProfile(
        target_roles=["engineer"],
        keywords=["python"],
        exclude_keywords=["senior"],
        preferred_locations=["New York"],
    )
    assert prefilter(profile, "Engineer", "Remote", "Python")
    assert not prefilter(profile, "Senior Engineer", "Remote", "Python")
    assert not prefilter(profile, "Engineering", "Boston", "Python")
    assert not prefilter(UserProfile(keywords=["java"]), "JavaScript", "", "")


@pytest.mark.unit
async def test_gemini_wrapper(monkeypatch, caplog):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(MissingLLMKeyError):
        await GeminiFlashClient().score_job("secret", {}, "title", "description")
    calls = []

    async def generate_content(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            text=json.dumps({"match_score": 125, "should_apply": True, "reason": "private reason"})
        )

    sdk = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    )
    result = await GeminiFlashClient(
        sdk_client=sdk, resume_char_limit=3, job_char_limit=4
    ).score_job("abcdef", {}, "title", "123456")
    assert result.match_score == 100
    assert '"resume": "abc"' in calls[0]["contents"]
    assert '"job_description": "1234"' in calls[0]["contents"]
    assert calls[0]["config"]["temperature"] == 0
    assert "private reason" not in caplog.text and "abcdef" not in caplog.text


@pytest.mark.unit
async def test_gemini_retries(monkeypatch):
    class Temporary(Exception):
        code = 429

    calls = 0

    async def generate_content(**kwargs):
        nonlocal calls
        calls += 1
        raise Temporary()

    async def no_sleep(_):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    sdk = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    )
    with pytest.raises(TransientLLMError):
        await GeminiFlashClient(sdk_client=sdk).score_job("", {}, "", "")
    assert calls == 4


async def test_max_scores_finishes_current_message(monkeypatch):
    import matcher.run as run

    event = JobDiscoveredEvent(
        payload=JobDiscoveredPayload(
            job_id=uuid.uuid4(), ats="lever", external_id="x", company_slug="x", title="Engineer"
        )
    )
    state = {"consumed": 0, "acked": 0, "disposed": False}

    class Queue:
        def __init__(self, *args):
            pass

        async def ensure_group(self, *args):
            pass

        async def consume(self, *args, **kwargs):
            state["consumed"] += 1
            return [SimpleNamespace(envelope=event, message_id="1")]

        async def ack(self, *args):
            state["acked"] += 1

        async def close(self):
            pass

    class Engine:
        async def dispose(self):
            state["disposed"] = True

    async def handle(*args, scores, **kwargs):
        scores.count += 2

    monkeypatch.setattr(
        run,
        "MatcherSettings",
        lambda: SimpleNamespace(
            matcher_database_url="unused",
            redis_url="unused",
            match_threshold=75,
            gemini_api_key=None,
            gemini_model="fake",
            llm_max_concurrency=1,
            llm_resume_char_limit=100,
            llm_job_char_limit=100,
        ),
    )
    monkeypatch.setattr(run, "RedisQueueClient", Queue)
    monkeypatch.setattr(run, "build_engine", lambda _: Engine())
    monkeypatch.setattr(run, "build_session_factory", lambda _: None)
    monkeypatch.setattr(run, "handle_event", handle)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda *args: None)
    await run.serve(max_scores=1)
    assert state == {"consumed": 1, "acked": 1, "disposed": True}
