"""API Phase 1B tests: auth safety, uploads, isolation, pagination, logging, stubs."""

from __future__ import annotations

import json
import logging
import re
import uuid

import boto3
import httpx
import pytest
from botocore.config import Config
from httpx import ASGITransport
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api import APISettings, SupabaseJWTAuth, create_app
from api.logging_config import JsonLogFormatter, request_id_var, tenant_id_var
from db import Settings
from llm import REQUIRED_VECTOR_DIM, EmbeddingConfig, GeminiFlashClient, MissingLLMKeyError
from schemas import (
    ApplicationTaskEvent,
    ApplicationTaskPayload,
    JobDiscoveredEvent,
    JobDiscoveredPayload,
    UserProfile,
)
from storage import S3StorageClient


def _make_api_settings(settings: Settings, **overrides: object) -> APISettings:
    base = {
        "app_env": "local",
        "dry_run": True,
        "app_db_role": settings.app_db_role,
        "migration_database_url": settings.migration_database_url,
        "database_url": settings.database_url,
        "redis_url": str(settings.redis_url),
        "s3_endpoint_url": settings.s3_endpoint_url,
        "s3_access_key_id": settings.s3_access_key_id,
        "s3_secret_access_key": settings.s3_secret_access_key,
        "s3_region": settings.s3_region,
        "s3_bucket": settings.s3_bucket,
        "dev_auth_enabled": True,
        "max_resume_bytes": 1024,
        "max_page_size": 5,
    }
    base.update(overrides)
    return APISettings(_env_file=None, **base)


@pytest.mark.parametrize("env_name", ["production", "staging"])
def test_api_refuses_to_start_with_dev_header_auth_outside_local(
    settings: Settings, env_name: str
) -> None:
    """DevHeaderAuth MUST refuse to start when APP_ENV != 'local'."""
    unsafe = _make_api_settings(settings, app_env=env_name, dev_auth_enabled=True)
    with pytest.raises(RuntimeError, match="DevHeaderAuth"):
        create_app(unsafe)


async def test_unconfigured_supabase_auth_rejects() -> None:
    from fastapi import HTTPException, Request

    provider = SupabaseJWTAuth()
    request = Request({"type": "http", "headers": []})
    with pytest.raises(HTTPException) as exc:
        await provider.get_tenant_id(request)
    assert exc.value.status_code == 401


async def test_schemas_and_llm_stub_contracts(monkeypatch) -> None:
    job_evt = JobDiscoveredEvent(
        payload=JobDiscoveredPayload(
            job_id=uuid.uuid4(),
            ats="ashby",
            external_id="a1",
            company_slug="acme",
            title="Sample job",
        )
    )
    assert job_evt.type == "job.discovered"
    assert job_evt.schema_version == 2

    app_evt = ApplicationTaskEvent(
        payload=ApplicationTaskPayload(
            application_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            job_id=uuid.uuid4(),
            resume_id=uuid.uuid4(),
        )
    )
    assert app_evt.type == "application.task"
    assert app_evt.payload.dry_run is True

    profile = UserProfile(headline="Backend Engineer", skills=["python", "postgres"])
    assert profile.skills == ["python", "postgres"]

    cfg = EmbeddingConfig()
    assert cfg.dimension == REQUIRED_VECTOR_DIM == 768
    llm_client = GeminiFlashClient(embedding_config=cfg)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(MissingLLMKeyError):
        await llm_client.generate_text("hello")
    with pytest.raises(MissingLLMKeyError):
        await llm_client.embed_texts(["hello"])


def test_json_log_formatter_includes_ids_and_scrubs_sensitive_fields() -> None:
    formatter = JsonLogFormatter()
    rt = request_id_var.set("req-123")
    tt = tenant_id_var.set("tenant-456")
    try:
        record = logging.LogRecord(
            name="api.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="test_event",
            args=(),
            exc_info=None,
        )
        record.safe_field = "ok"
        record.profile_json = {"secret": "must-not-log"}
        record.answers_json = {"q": "must-not-log"}
        record.parsed_text = "resume body must not log"
        record.resume_content = b"%PDF-secret"
        parsed = json.loads(formatter.format(record))
    finally:
        request_id_var.reset(rt)
        tenant_id_var.reset(tt)

    assert parsed["request_id"] == "req-123"
    assert parsed["tenant_id"] == "tenant-456"
    assert parsed["safe_field"] == "ok"
    for forbidden in ("profile_json", "answers_json", "parsed_text", "resume_content"):
        assert forbidden not in parsed


async def test_health_and_ready_endpoints(
    settings: Settings,
    app_engine: AsyncEngine,
) -> None:
    api_cfg = _make_api_settings(settings)
    app = create_app(api_cfg, engine=app_engine)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}
            assert "X-Request-Id" in health.headers

            ready = await client.get("/ready")
            assert ready.status_code == 200
            assert ready.json() == {
                "status": "ready",
                "checks": {"postgres": True, "redis": True},
            }


async def test_resume_upload_validation_and_tenant_key(
    settings: Settings,
    app_engine: AsyncEngine,
    owner_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Reject oversized, bad content-type, and bad magic bytes; store valid PDF in MinIO."""
    api_cfg = _make_api_settings(settings, max_resume_bytes=256)
    storage = S3StorageClient(
        bucket=settings.s3_bucket,
        endpoint_url=settings.s3_endpoint_url,
        access_key_id=settings.s3_access_key_id,
        secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
    )
    raw_s3 = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )

    app = create_app(api_cfg, engine=app_engine, storage_client=storage)
    created_user_id: uuid.UUID | None = None
    uploaded_key: str | None = None

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                # Create user via dev-only endpoint.
                user_resp = await client.post(
                    "/users",
                    json={
                        "email": f"upload-{uuid.uuid4().hex[:8]}@example.com",
                        "full_name": "Uploader",
                        "profile_json": {},
                    },
                )
                assert user_resp.status_code == 201
                created_user_id = uuid.UUID(user_resp.json()["id"])
                headers = {"X-Tenant-Id": str(created_user_id)}

                # 1. Wrong content type -> 415
                bad_ct = await client.post(
                    "/resumes",
                    headers=headers,
                    files={"file": ("notes.txt", b"%PDF-1.4\n", "text/plain")},
                )
                assert bad_ct.status_code == 415

                # 2. PDF content-type but wrong magic bytes -> 400
                bad_magic = await client.post(
                    "/resumes",
                    headers=headers,
                    files={"file": ("fake.pdf", b"NOT-A-PDF-FILE", "application/pdf")},
                )
                assert bad_magic.status_code == 400

                # 3. Oversized PDF -> 413
                big_pdf = b"%PDF-1.7\n" + (b"x" * 300)
                too_big = await client.post(
                    "/resumes",
                    headers=headers,
                    files={"file": ("huge.pdf", big_pdf, "application/pdf")},
                )
                assert too_big.status_code == 413

                # 4. Valid PDF with adversarial filename -> 201, tenant-scoped UUID key
                valid_pdf = b"%PDF-1.7\n%hello-autoapply\n"
                ok = await client.post(
                    "/resumes",
                    headers=headers,
                    files={"file": ("../../evil-client-name.pdf", valid_pdf, "application/pdf")},
                )
                assert ok.status_code == 201, ok.text
                body = ok.json()
                uploaded_key = body["s3_key"]
                assert "evil-client-name" not in uploaded_key
                assert re.fullmatch(
                    rf"tenants/{created_user_id}/resumes/[0-9a-f-]{{36}}\.pdf",
                    uploaded_key,
                )

                # Confirm bytes landed in MinIO.
                assert await storage.download_bytes(uploaded_key) == valid_pdf

                # Confirm parsed_text and embedding are NULL in Postgres.
                async with owner_session_factory() as session:
                    async with session.begin():
                        await session.execute(
                            text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                            {"tid": str(created_user_id)},
                        )
                        row = (
                            await session.execute(
                                text(
                                    "SELECT parsed_text, embedding FROM resumes WHERE id = :rid"
                                ),
                                {"rid": uuid.UUID(body["id"])},
                            )
                        ).one()
                        assert row.parsed_text is None
                        assert row.embedding is None
    finally:
        if uploaded_key:
            raw_s3.delete_object(Bucket=settings.s3_bucket, Key=uploaded_key)
        if created_user_id:
            async with owner_session_factory() as session:
                async with session.begin():
                    await session.execute(
                        text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                        {"tid": str(created_user_id)},
                    )
                    await session.execute(
                        text("DELETE FROM users WHERE id = :tid"),
                        {"tid": created_user_id},
                    )


async def test_api_cross_tenant_isolation_and_pagination(
    settings: Settings,
    app_engine: AsyncEngine,
    seeded_tenants: dict[str, object],
) -> None:
    """Tenant A cannot see Tenant B's resumes or applications via the HTTP API."""
    api_cfg = _make_api_settings(settings, max_page_size=5)
    app = create_app(api_cfg, engine=app_engine)

    user_a_id = seeded_tenants["user_a_id"]
    resume_a_id = str(seeded_tenants["resume_a_id"])
    resume_b_id = str(seeded_tenants["resume_b_id"])
    app_a_id = str(seeded_tenants["app_a_id"])
    app_b_id = str(seeded_tenants["app_b_id"])
    job_id = str(seeded_tenants["job_id"])

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            headers_a = {"X-Tenant-Id": str(user_a_id)}

            # Missing header -> 401
            assert (await client.get("/me")).status_code == 401

            # GET /me returns Tenant A only
            me = await client.get("/me", headers=headers_a)
            assert me.status_code == 200
            assert me.json()["id"] == str(user_a_id)

            # GET /resumes returns Tenant A's resume only
            resumes = await client.get("/resumes", headers=headers_a, params={"page_size": 5})
            assert resumes.status_code == 200
            resume_ids = [r["id"] for r in resumes.json()["items"]]
            assert resume_a_id in resume_ids
            assert resume_b_id not in resume_ids

            # GET /applications returns Tenant A's application only
            apps = await client.get("/applications", headers=headers_a, params={"page_size": 5})
            assert apps.status_code == 200
            app_ids = [a["id"] for a in apps.json()["items"]]
            assert app_a_id in app_ids
            assert app_b_id not in app_ids

            # GET /jobs returns the global job
            jobs = await client.get("/jobs", headers=headers_a, params={"page_size": 5})
            assert jobs.status_code == 200
            job_ids = [j["id"] for j in jobs.json()["items"]]
            assert job_id in job_ids

            # Hard max page size enforced on both GET /jobs and GET /applications
            assert (
                await client.get("/jobs", headers=headers_a, params={"page_size": 6})
            ).status_code == 422
            assert (
                await client.get("/applications", headers=headers_a, params={"page_size": 6})
            ).status_code == 422
