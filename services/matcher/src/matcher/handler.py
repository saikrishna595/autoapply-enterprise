"""Process discovery events with tenant scoped reads and short transactions."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from autoapply_queue import QueueClient
from db import Application, Job, Resume, User, tenant_session
from db.models import ProcessedEvent
from llm import GeminiFlashClient, MissingLLMKeyError, TransientLLMError
from schemas import ApplicationTaskEvent, ApplicationTaskPayload, JobDiscoveredEvent, UserProfile

logger = logging.getLogger(__name__)


def contains_phrase(text_value: str, phrase: str) -> bool:
    words = phrase.strip().split()
    if not words:
        return False
    pattern = r"\s+".join(re.escape(word) for word in words)
    return re.search(r"(?<!\w)" + pattern + r"(?!\w)", text_value, re.IGNORECASE) is not None


def prefilter(profile: UserProfile, title: str, location: str, description: str) -> bool:
    if any(contains_phrase(title, term) for term in profile.exclude_keywords):
        return False
    if profile.preferred_locations and not (
        any(contains_phrase(location, loc) for loc in profile.preferred_locations)
        or (profile.remote_ok and contains_phrase(location, "remote"))
    ):
        return False
    return any(contains_phrase(title, role) for role in profile.target_roles) or any(
        contains_phrase(title + " " + description, keyword) for keyword in profile.keywords
    )


@dataclass
class ScoreCounter:
    count: int = 0


async def handle_event(
    event: JobDiscoveredEvent,
    factory,
    llm: GeminiFlashClient,
    queue: QueueClient,
    *,
    consumer_group: str = "matcher",
    threshold: int = 75,
    scores: ScoreCounter | None = None,
) -> None:
    async with factory() as session:
        if await session.get(ProcessedEvent, (consumer_group, event.event_id)):
            return
        job = await session.get(Job, event.payload.job_id)
        if job is None:
            raise ValueError("Discovered job does not exist")
        title, location, description = job.title, job.location, job.description
        tenants = (
            (await session.execute(text("SELECT * FROM public.list_active_tenant_ids()")))
            .scalars()
            .all()
        )

    for tenant in tenants:
        async with tenant_session(factory, tenant) as session:
            user = await session.get(User, tenant)
            resume = (
                await session.execute(
                    select(Resume).where(Resume.tenant_id == tenant, Resume.is_primary.is_(True))
                )
            ).scalar_one_or_none()
            existing = (
                await session.execute(
                    select(Application.id).where(
                        Application.tenant_id == tenant, Application.job_id == event.payload.job_id
                    )
                )
            ).scalar_one_or_none()
            if user is None or resume is None or existing is not None:
                continue
            profile_data = dict(user.profile_json)
            resume_id, resume_text = resume.id, resume.parsed_text
        try:
            profile = UserProfile.model_validate(profile_data)
            if not prefilter(profile, title, location, description):
                continue
            if scores is not None:
                scores.count += 1
            result = await llm.score_job(
                resume_text
                if resume_text is not None
                else json.dumps(profile_data, separators=(",", ":")),
                profile,
                title,
                description,
            )
        except (TransientLLMError, MissingLLMKeyError):
            raise
        except Exception as exc:
            logger.warning(
                "tenant_scoring_failed",
                extra={"tenant_id": str(tenant), "error_type": type(exc).__name__},
            )
            continue
        status = "queued" if result.should_apply and result.match_score >= threshold else "skipped"
        async with tenant_session(factory, tenant) as session:
            stmt = (
                insert(Application)
                .values(
                    tenant_id=tenant,
                    job_id=event.payload.job_id,
                    resume_id=resume_id,
                    status=status,
                    match_score=result.match_score,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "job_id"])
                .returning(Application.id)
            )
            app_id = (await session.execute(stmt)).scalar_one_or_none()
        if app_id is not None and status == "queued":
            await queue.publish(
                "applications.queued",
                ApplicationTaskEvent(
                    payload=ApplicationTaskPayload(
                        application_id=app_id,
                        tenant_id=tenant,
                        job_id=event.payload.job_id,
                        resume_id=resume_id,
                    )
                ),
            )
    async with factory.begin() as session:
        await session.execute(
            insert(ProcessedEvent)
            .values(consumer_group=consumer_group, event_id=event.event_id)
            .on_conflict_do_nothing()
        )
