"""FastAPI application factory, middleware, and Phase 1B HTTP endpoints."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.auth import AuthProvider, build_auth_provider
from api.config import APISettings
from api.logging_config import configure_logging, request_id_var, tenant_id_var
from autoapply_queue import RedisQueueClient
from db import (
    Application,
    Job,
    Resume,
    User,
    build_engine,
    build_session_factory,
    create_user,
    tenant_session,
)
from schemas import (
    ApplicationResponse,
    ApplicationStatus,
    HealthResponse,
    JobResponse,
    Page,
    ReadyResponse,
    ResumeResponse,
    UserCreateRequest,
    UserProfile,
    UserResponse,
)
from storage import S3StorageClient, StorageClient, build_resume_key

logger = logging.getLogger(__name__)

PDF_MAGIC_PREFIX = b"%PDF-"
PDF_CONTENT_TYPE = "application/pdf"
UPLOAD_CHUNK_SIZE = 64 * 1024


def _validate_page_size(page_size: int, max_page_size: int) -> None:
    if page_size > max_page_size:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"page_size must be <= {max_page_size}.",
        )


def _get_settings(request: Request) -> APISettings:
    return request.app.state.settings


def _get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return request.app.state.session_factory


def _get_storage(request: Request) -> StorageClient:
    return request.app.state.storage


def _get_queue(request: Request) -> RedisQueueClient:
    return request.app.state.queue


async def _require_tenant(request: Request) -> uuid.UUID:
    provider: AuthProvider = request.app.state.auth_provider
    return await provider.get_tenant_id(request)


async def _read_bounded_pdf(upload: UploadFile, max_bytes: int) -> bytes:
    if upload.content_type != PDF_CONTENT_TYPE:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Only {PDF_CONTENT_TYPE} uploads are accepted.",
        )

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Resume exceeds maximum allowed size of {max_bytes} bytes.",
            )
        chunks.append(chunk)

    data = b"".join(chunks)
    if not data.startswith(PDF_MAGIC_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is not a valid PDF (missing %PDF- signature).",
        )
    return data


def create_app(
    settings: APISettings | None = None,
    *,
    engine: AsyncEngine | None = None,
    storage_client: StorageClient | None = None,
    queue_client: RedisQueueClient | None = None,
) -> FastAPI:
    """Create and configure the FastAPI app.

    Raises immediately if ``DevHeaderAuth`` is enabled when ``APP_ENV != 'local'``.
    """
    cfg = settings or APISettings()  # type: ignore[call-arg]
    configure_logging(cfg.log_level)

    # Validate auth configuration eagerly before accepting requests.
    auth_provider = build_auth_provider(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Re-verify auth safety on startup in case state was mutated.
        app.state.auth_provider = build_auth_provider(cfg)

        owns_engine = engine is None
        db_engine = engine or build_engine(
            cfg.database_url,
            pool_size=cfg.db_pool_size,
            max_overflow=cfg.db_max_overflow,
            echo=cfg.db_echo,
            disable_prepared_statements=cfg.db_disable_prepared_statements,
        )
        owns_queue = queue_client is None
        q_client = queue_client or RedisQueueClient(
            str(cfg.redis_url),
            min_idle_ms=cfg.queue_min_idle_ms,
            max_retries=cfg.queue_max_retries,
        )
        s_client = storage_client or S3StorageClient(
            bucket=cfg.s3_bucket,
            endpoint_url=cfg.s3_endpoint_url,
            public_endpoint_url=cfg.s3_public_endpoint_url,
            access_key_id=cfg.s3_access_key_id,
            secret_access_key=cfg.s3_secret_access_key,
            region_name=cfg.s3_region,
        )

        app.state.settings = cfg
        app.state.engine = db_engine
        app.state.session_factory = build_session_factory(db_engine)
        app.state.queue = q_client
        app.state.storage = s_client

        logger.info("api_startup", extra={"app_env": cfg.app_env, "dry_run": cfg.dry_run})
        try:
            yield
        finally:
            if owns_queue:
                await q_client.close()
            if owns_engine:
                await db_engine.dispose()
            logger.info("api_shutdown")

    app = FastAPI(
        title="autoapply-enterprise API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[origin.strip() for origin in cfg.cors_origins.split(",") if origin.strip()],
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Tenant-Id", "X-Request-Id"],
    )
    app.state.settings = cfg
    app.state.auth_provider = auth_provider

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        raw_req_id = request.headers.get("X-Request-Id", "").strip()
        req_id = raw_req_id[:64] if raw_req_id else str(uuid.uuid4())
        req_token = request_id_var.set(req_id)
        tenant_token = tenant_id_var.set(None)
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-Id"] = req_id
            return response
        finally:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.info(
                "http_request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                },
            )
            request_id_var.reset(req_token)
            tenant_id_var.reset(tenant_token)

    @app.get("/health", response_model=HealthResponse, tags=["ops"])
    async def health() -> HealthResponse:
        """Liveness probe."""
        return HealthResponse(status="ok")

    @app.get("/ready", response_model=ReadyResponse, tags=["ops"])
    async def ready(
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
        q_client: RedisQueueClient = Depends(_get_queue),
    ) -> JSONResponse:
        """Readiness probe verifying Postgres and Redis connectivity."""
        checks = {"postgres": False, "redis": False}
        try:
            async with session_factory() as session:
                await session.execute(text("SELECT 1"))
            checks["postgres"] = True
        except Exception:
            logger.exception("readiness_postgres_failed")

        try:
            checks["redis"] = await q_client.ping()
        except Exception:
            logger.exception("readiness_redis_failed")

        all_ok = all(checks.values())
        body = ReadyResponse(status="ready" if all_ok else "degraded", checks=checks)
        return JSONResponse(
            status_code=status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
            content=body.model_dump(),
        )

    @app.post(
        "/users",
        response_model=UserResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["users"],
    )
    async def create_user_dev(
        payload: UserCreateRequest,
        cfg: APISettings = Depends(_get_settings),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
    ) -> UserResponse:
        """DEV-ONLY user creation endpoint using ``db.create_user``."""
        if cfg.app_env != "local" or not cfg.dev_auth_enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="POST /users is available only in local development.",
            )
        try:
            user = await create_user(
                session_factory,
                email=payload.email,
                full_name=payload.full_name,
                profile_json=payload.profile_json,
            )
        except IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A user with that email already exists.",
            ) from exc

        tenant_id_var.set(str(user.id))
        logger.info("user_created", extra={"user_id": str(user.id)})
        return UserResponse.model_validate(user)

    @app.get("/me", response_model=UserResponse, tags=["users"])
    async def get_me(
        tenant_id: uuid.UUID = Depends(_require_tenant),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
    ) -> UserResponse:
        """Return the authenticated tenant's user row."""
        async with tenant_session(session_factory, tenant_id) as session:
            user = (
                await session.execute(select(User).where(User.id == tenant_id))
            ).scalar_one_or_none()
        if user is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
        return UserResponse.model_validate(user)

    @app.patch("/me", response_model=UserResponse, tags=["users"])
    async def update_me(
        profile: UserProfile,
        tenant_id: uuid.UUID = Depends(_require_tenant),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
    ) -> UserResponse:
        async with tenant_session(session_factory, tenant_id) as session:
            user = await session.get(User, tenant_id, with_for_update=True)
            if user is None:
                raise HTTPException(status_code=404, detail="User not found.")
            user.profile_json = UserProfile.model_validate(
                {**user.profile_json, **profile.model_dump(exclude_unset=True)}
            ).model_dump()
            await session.flush()
            return UserResponse.model_validate(user)

    @app.post(
        "/resumes",
        response_model=ResumeResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["resumes"],
    )
    async def upload_resume(
        file: UploadFile = File(...),
        is_primary: bool = Form(default=False),
        tenant_id: uuid.UUID = Depends(_require_tenant),
        cfg: APISettings = Depends(_get_settings),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
        storage: StorageClient = Depends(_get_storage),
    ) -> ResumeResponse:
        """Validate and upload a tenant-scoped PDF resume; leave parsed_text and embedding null."""
        data = await _read_bounded_pdf(file, cfg.max_resume_bytes)
        key = build_resume_key(tenant_id)
        await storage.upload_bytes(key, data, content_type=PDF_CONTENT_TYPE)

        try:
            async with tenant_session(session_factory, tenant_id) as session:
                resume = Resume(
                    tenant_id=tenant_id,
                    s3_key=key,
                    parsed_text=None,
                    embedding=None,
                    embedding_model=None,
                    is_primary=is_primary,
                )
                session.add(resume)
                await session.flush()
                await session.refresh(resume)
        except IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Resume conflicts with existing tenant constraints (e.g., primary resume).",
            ) from exc

        logger.info(
            "resume_uploaded",
            extra={
                "resume_id": str(resume.id),
                "s3_key": key,
                "size_bytes": len(data),
                "is_primary": is_primary,
            },
        )
        return ResumeResponse.model_validate(resume)

    @app.get("/resumes", response_model=Page[ResumeResponse], tags=["resumes"])
    async def list_resumes(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1),
        tenant_id: uuid.UUID = Depends(_require_tenant),
        cfg: APISettings = Depends(_get_settings),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
    ) -> Page[ResumeResponse]:
        """List resumes belonging to the authenticated tenant (paginated)."""
        _validate_page_size(page_size, cfg.max_page_size)
        offset = (page - 1) * page_size
        async with tenant_session(session_factory, tenant_id) as session:
            total = int((await session.execute(select(func.count(Resume.id)))).scalar_one())
            rows = (
                (
                    await session.execute(
                        select(Resume)
                        .order_by(Resume.created_at.desc(), Resume.id.desc())
                        .offset(offset)
                        .limit(page_size)
                    )
                )
                .scalars()
                .all()
            )
        items = [ResumeResponse.model_validate(r) for r in rows]
        return Page(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            has_next=(offset + len(items)) < total,
        )

    @app.get("/jobs", response_model=Page[JobResponse], tags=["jobs"])
    async def list_jobs(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1),
        tenant_id: uuid.UUID = Depends(_require_tenant),
        cfg: APISettings = Depends(_get_settings),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
    ) -> Page[JobResponse]:
        """List global discovered jobs (paginated, SELECT only)."""
        _validate_page_size(page_size, cfg.max_page_size)
        offset = (page - 1) * page_size
        async with tenant_session(session_factory, tenant_id) as session:
            total = int((await session.execute(select(func.count(Job.id)))).scalar_one())
            rows = (
                (
                    await session.execute(
                        select(Job)
                        .order_by(Job.discovered_at.desc(), Job.id.desc())
                        .offset(offset)
                        .limit(page_size)
                    )
                )
                .scalars()
                .all()
            )
        items = [JobResponse.model_validate(j) for j in rows]
        return Page(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            has_next=(offset + len(items)) < total,
        )

    @app.get("/applications", response_model=Page[ApplicationResponse], tags=["applications"])
    async def list_applications(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1),
        status_filter: str | None = Query(default=None, alias="status"),
        tenant_id: uuid.UUID = Depends(_require_tenant),
        cfg: APISettings = Depends(_get_settings),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
    ) -> Page[ApplicationResponse]:
        """List applications belonging to the authenticated tenant (paginated)."""
        _validate_page_size(page_size, cfg.max_page_size)
        offset = (page - 1) * page_size
        statuses = [value.strip() for value in status_filter.split(",")] if status_filter else []
        from typing import get_args

        if any(value not in get_args(ApplicationStatus) for value in statuses):
            raise HTTPException(status_code=422, detail="Invalid application status.")
        conditions = [Application.status.in_(statuses)] if statuses else []
        async with tenant_session(session_factory, tenant_id) as session:
            total = int(
                (
                    await session.execute(select(func.count(Application.id)).where(*conditions))
                ).scalar_one()
            )
            rows = (
                (
                    await session.execute(
                        select(Application)
                        .where(*conditions)
                        .order_by(Application.created_at.desc(), Application.id.desc())
                        .offset(offset)
                        .limit(page_size)
                    )
                )
                .scalars()
                .all()
            )
        items = [ApplicationResponse.model_validate(a) for a in rows]
        return Page(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            has_next=(offset + len(items)) < total,
        )

    @app.get("/jobs/{job_id}", response_model=JobResponse, tags=["jobs"])
    async def get_job(
        job_id: uuid.UUID,
        tenant_id: uuid.UUID = Depends(_require_tenant),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
    ) -> JobResponse:
        async with tenant_session(session_factory, tenant_id) as session:
            job = await session.get(Job, job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Job not found.")
            return JobResponse.model_validate(job)

    @app.get("/applications/{application_id}/screenshot-url")
    async def screenshot_url(
        application_id: uuid.UUID,
        tenant_id: uuid.UUID = Depends(_require_tenant),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
        storage: StorageClient = Depends(_get_storage),
    ) -> dict[str, str]:
        async with tenant_session(session_factory, tenant_id) as session:
            app = await session.get(Application, application_id)
            if app is None or not app.screenshot_s3_key:
                raise HTTPException(status_code=404, detail="Screenshot not found.")
            key = app.screenshot_s3_key
        return {"url": await storage.get_presigned_url(key, expires_in_seconds=300)}

    @app.post("/applications/{application_id}/retry", response_model=ApplicationResponse)
    async def retry_application(
        application_id: uuid.UUID,
        tenant_id: uuid.UUID = Depends(_require_tenant),
        session_factory: async_sessionmaker[AsyncSession] = Depends(_get_session_factory),
    ) -> ApplicationResponse:
        async with tenant_session(session_factory, tenant_id) as session:
            app = await session.get(Application, application_id, with_for_update=True)
            if app is None:
                raise HTTPException(status_code=404, detail="Application not found.")
            if app.status not in ("failed", "needs_action"):
                raise HTTPException(status_code=409, detail="Application cannot be retried.")
            app.status = "queued"
            app.error_message = None
            await session.flush()
            await session.refresh(app)
            return ApplicationResponse.model_validate(app)

    return app
