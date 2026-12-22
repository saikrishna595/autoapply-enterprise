"""Claim and process applications without retaining browser or database sessions."""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

from playwright.async_api import async_playwright
from sqlalchemy import func, select, text

from db import Application, Job, Resume, User, UserQACache, tenant_session
from llm import GeminiFlashClient
from schemas import UserProfile
from storage import StorageClient
from worker_apply.adapters import ADAPTERS, ActionRequired

logger = logging.getLogger(__name__)


async def claim_next_application(factory) -> tuple[uuid.UUID, uuid.UUID] | None:
    async with factory.begin() as session:
        row = (await session.execute(text("SELECT * FROM public.claim_next_application()"))).first()
        return (row[0], row[1]) if row else None


async def update_application(factory, tenant, application_id, **values):
    async with tenant_session(factory, tenant) as session:
        app = await session.get(Application, application_id)
        if app is None:
            raise ValueError("Application missing")
        for key, value in values.items():
            setattr(app, key, value)


async def within_cap(factory, tenant, cap: int) -> bool:
    # Serialize checks per tenant. Applying rows reserve slots until they finish.
    lock = int.from_bytes(hashlib.sha256(tenant.bytes).digest()[:8], "big", signed=True)
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    async with tenant_session(factory, tenant) as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock})
        count = (
            await session.execute(
                select(func.count())
                .select_from(Application)
                .where(
                    Application.tenant_id == tenant,
                    Application.status.in_(["applying", "applied"]),
                    Application.updated_at >= start,
                )
            )
        ).scalar_one()
        return count <= cap


async def process_application(
    factory,
    application_id: uuid.UUID,
    tenant: uuid.UUID,
    storage: StorageClient,
    llm: GeminiFlashClient,
    *,
    dry_run: bool = True,
    max_daily: int = 20,
    adapter_factory=None,
    browser_factory=async_playwright,
) -> None:
    try:
        if not await within_cap(factory, tenant, max_daily):
            await update_application(
                factory,
                tenant,
                application_id,
                status="skipped",
                error_message="Daily application cap reached",
            )
            return
        async with tenant_session(factory, tenant) as session:
            app = await session.get(Application, application_id)
            if app is None:
                raise ValueError("Application missing")
            job = await session.get(Job, app.job_id)
            resume = await session.get(Resume, app.resume_id)
            user = await session.get(User, tenant)
            if job is None or resume is None or user is None:
                raise ValueError("Application data missing")
            ats, url, key = job.ats, job.url, resume.s3_key
            name, email = user.full_name, user.email
            profile = UserProfile.model_validate(user.profile_json)
            resume_text = resume.parsed_text or json.dumps(user.profile_json, separators=(",", ":"))

        answers: dict[str, str] = {}

        async def answer(question: str) -> str:
            if question in answers:
                return answers[question]
            vector = await llm.embed_text(question)
            async with tenant_session(factory, tenant) as session:
                cached = (
                    await session.execute(
                        select(UserQACache)
                        .where(
                            UserQACache.tenant_id == tenant,
                            UserQACache.question_embedding.cosine_distance(vector) <= 0.10,
                        )
                        .order_by(UserQACache.question_embedding.cosine_distance(vector))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if cached:
                    answers[question] = cached.answer_text
                    return cached.answer_text
            value = await llm.answer_question(question, resume_text, profile)
            async with tenant_session(factory, tenant) as session:
                session.add(
                    UserQACache(
                        tenant_id=tenant,
                        question_text=question,
                        question_embedding=vector,
                        answer_text=value,
                    )
                )
            answers[question] = value
            return value

        pdf = await storage.download_bytes(key)
        adapter = adapter_factory(ats) if adapter_factory else ADAPTERS[ats]()
        with tempfile.TemporaryDirectory(prefix="autoapply-") as directory:
            path = Path(directory) / "resume.pdf"
            path.write_bytes(pdf)
            async with browser_factory() as playwright:
                browser = await playwright.chromium.launch()
                try:
                    context = await browser.new_context()
                    try:
                        page = await context.new_page()
                        try:
                            screenshot = await adapter.fill_form(
                                page,
                                url=url,
                                full_name=name,
                                email=email,
                                profile=profile,
                                resume_path=path,
                                answer=answer,
                                dry_run=dry_run,
                            )
                            status, error = "applied", None
                        except ActionRequired:
                            screenshot = await page.screenshot(full_page=True)
                            status, error = "needs_action", None
                    finally:
                        await context.close()
                finally:
                    await browser.close()
        screenshot_key = f"tenants/{tenant}/screenshots/{application_id}.png"
        await storage.upload_bytes(screenshot_key, screenshot, content_type="image/png")
        await update_application(
            factory,
            tenant,
            application_id,
            status=status,
            screenshot_s3_key=screenshot_key,
            answers_json=answers,
            error_message=error,
        )
    except Exception as exc:
        logger.warning(
            "application_failed",
            extra={"application_id": str(application_id), "error_type": type(exc).__name__},
        )
        await update_application(
            factory,
            tenant,
            application_id,
            status="failed",
            error_message="Application processing failed",
        )
