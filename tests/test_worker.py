"""Worker tests using local browser fixtures and the Compose stack."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from conftest import replace_db_name, run_alembic
from db import (
    Application,
    Job,
    Resume,
    UserQACache,
    build_engine,
    build_session_factory,
    create_user,
    tenant_session,
)
from llm import EmbeddingConfig, GeminiFlashClient
from storage import S3StorageClient
from worker_apply.adapters import GreenhouseAdapter
from worker_apply.processor import claim_next_application, process_application

FIXTURES = Path(__file__).parent / "fixtures"


@pytest_asyncio.fixture(scope="module")
async def worker_db(settings):
    name = f"worker_test_{uuid.uuid4().hex[:10]}"
    admin = build_engine(
        replace_db_name(settings.migration_database_url, "postgres"), poolclass=NullPool
    )
    owner = build_engine(replace_db_name(settings.migration_database_url, name), poolclass=NullPool)
    url = (
        make_url(settings.worker_database_url)
        .set(database=name)
        .render_as_string(hide_password=False)
    )
    worker = build_engine(url, poolclass=NullPool)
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
                "WORKER_DB_ROLE": settings.worker_db_role,
            },
        )
        assert result.returncode == 0, result.stderr
        yield owner, worker
    finally:
        await owner.dispose()
        await worker.dispose()
        async with admin.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text(f'DROP DATABASE "{name}"'))
        await admin.dispose()


@pytest_asyncio.fixture
async def worker_data(worker_db):
    owner, worker = worker_db
    async with owner.begin() as conn:
        await conn.execute(text("TRUNCATE users, jobs CASCADE"))
    factory = build_session_factory(owner)
    user = await create_user(
        factory,
        email="worker@example.com",
        full_name="Jane Doe",
        profile_json={"target_roles": ["Engineer"], "work_authorization": "Authorized"},
    )
    async with factory.begin() as session:
        job = Job(
            ats="greenhouse",
            external_id="fixture",
            company_slug="fixture",
            title="Engineer",
            location="Remote",
            description="Python",
            url=(FIXTURES / "greenhouse.html").resolve().as_uri(),
            content_hash="hash",
        )
        session.add(job)
        await session.flush()
        job_id = job.id
    async with tenant_session(factory, user.id) as session:
        resume = Resume(
            tenant_id=user.id, s3_key=f"tenants/{user.id}/resumes/test.pdf", is_primary=True
        )
        session.add(resume)
        await session.flush()
        app = Application(tenant_id=user.id, job_id=job_id, resume_id=resume.id, status="queued")
        session.add(app)
        await session.flush()
        app_id, key = app.id, resume.s3_key
    return build_session_factory(worker), factory, user.id, app_id, key, job_id


class FakeLLM:
    def __init__(self):
        self.answers = 0

    async def embed_text(self, question):
        return [1.0] + [0.0] * 767

    async def answer_question(self, question, resume, profile):
        self.answers += 1
        return "Relevant experience"


async def test_claim_is_atomic_and_permissions(worker_data, worker_db):
    factory, owner, tenant, app_id, _, _ = worker_data
    claims = await asyncio.gather(claim_next_application(factory), claim_next_application(factory))
    assert claims.count((app_id, tenant)) == 1 and claims.count(None) == 1
    async with factory() as session:
        assert (await session.execute(select(UserQACache))).scalars().all() == []
    with pytest.raises(DBAPIError):
        async with worker_db[1].begin() as conn:
            await conn.execute(text("UPDATE jobs SET title = title"))


async def test_worker_cache_is_tenant_scoped(worker_data):
    factory, owner, tenant, _, _, _ = worker_data
    second = await create_user(owner, email="second@example.com", full_name="Second")
    vector = [1.0] + [0.0] * 767
    for user_id in (tenant, second.id):
        async with tenant_session(owner, user_id) as session:
            session.add(
                UserQACache(
                    tenant_id=user_id,
                    question_text="Question",
                    question_embedding=vector,
                    answer_text="Private",
                )
            )
    async with tenant_session(factory, tenant) as session:
        rows = (await session.execute(select(UserQACache))).scalars().all()
        assert [row.tenant_id for row in rows] == [tenant]


@pytest.mark.parametrize("captcha", [False, True])
async def test_browser_dry_run_and_captcha(worker_data, settings, captcha):
    factory, owner, tenant, app_id, key, job_id = worker_data
    storage = S3StorageClient(
        bucket=settings.s3_bucket,
        endpoint_url=settings.s3_endpoint_url,
        access_key_id=settings.s3_access_key_id,
        secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
    )
    await storage.upload_bytes(key, b"%PDF-1.7\nfixture", content_type="application/pdf")
    if captcha:
        async with owner.begin() as session:
            job = await session.get(Job, job_id)
            job.url = (FIXTURES / "captcha.html").resolve().as_uri()
    assert await claim_next_application(factory) == (app_id, tenant)
    llm = FakeLLM()
    checks = []

    class CheckedAdapter(GreenhouseAdapter):
        async def fill_form(self, page, **kwargs):
            result = await super().fill_form(page, **kwargs)
            checks.append(
                await page.evaluate("""() => ({
                name: document.querySelector('[name=name]').value,
                file: document.querySelector('[name=resume]').files.length,
                    authorization: document.querySelector('[name=authorization]').value,
                submitted: document.body.dataset.submitted || ''
            })""")
            )
            return result

    try:
        await process_application(
            factory,
            app_id,
            tenant,
            storage,
            llm,
            dry_run=True,
            adapter_factory=lambda _: CheckedAdapter(allow_local=True),
        )
        async with tenant_session(factory, tenant) as session:
            app = await session.get(Application, app_id)
            assert app.status == ("needs_action" if captcha else "applied")
            screenshot = await storage.download_bytes(app.screenshot_s3_key)
            assert screenshot.startswith(b"\x89PNG")
            cached = (await session.execute(select(UserQACache))).scalars().all()
            assert len(cached) == (0 if captcha else 1)
        assert llm.answers == (0 if captcha else 1)
        if not captcha:
            assert checks == [
                {"name": "Jane Doe", "file": 1, "authorization": "Authorized", "submitted": ""}
            ]
    finally:
        for object_key in (key, f"tenants/{tenant}/screenshots/{app_id}.png"):
            await asyncio.to_thread(
                storage._client.delete_object, Bucket=settings.s3_bucket, Key=object_key
            )


@pytest.mark.unit
async def test_embedding_normalization_and_dimensions():
    async def embed_content(**kwargs):
        return SimpleNamespace(embeddings=[SimpleNamespace(values=[3.0, 4.0, 5.0])])

    sdk = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(embed_content=embed_content)))
    llm = GeminiFlashClient(sdk_client=sdk, embedding_config=EmbeddingConfig(dimension=2))
    assert await llm.embed_text("question") == pytest.approx([0.6, 0.8])
    llm.embedding_config.dimension = 4
    with pytest.raises(ValueError, match="dimension mismatch"):
        await llm.embed_text("question")
