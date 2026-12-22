"""Job upserts and publication of pending discovery events."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from autoapply_queue import QueueClient
from db import Job
from discovery.boards import Posting
from schemas import JobDiscoveredEvent, JobDiscoveredPayload

logger = logging.getLogger(__name__)
STREAM = "jobs.discovered"


@dataclass
class UpsertCounts:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0


async def upsert_jobs(
    factory: async_sessionmaker[AsyncSession], postings: list[Posting]
) -> UpsertCounts:
    counts = UpsertCounts()
    # Consistent ordering also avoids deadlocks between overlapping pollers.
    unique = {(p.ats, p.external_id): p for p in postings}
    async with factory.begin() as session:
        for key in sorted(unique):
            p = unique[key]
            values = {
                "ats": p.ats,
                "external_id": p.external_id,
                "company_slug": p.company_slug,
                "title": p.title,
                "location": p.location,
                "description": p.description,
                "url": p.url,
                "content_hash": p.content_hash,
            }
            stmt = (
                insert(Job)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["ats", "external_id"])
                .returning(Job.id)
            )
            if (await session.execute(stmt)).scalar_one_or_none() is not None:
                counts.inserted += 1
                continue
            job = (
                await session.execute(
                    select(Job)
                    .where(Job.ats == p.ats, Job.external_id == p.external_id)
                    .with_for_update()
                )
            ).scalar_one()
            outcome: Literal["updated", "unchanged"]
            if job.content_hash != p.content_hash:
                for field, value in values.items():
                    setattr(job, field, value)
                outcome = "updated"
            else:
                outcome = "unchanged"
            if outcome == "updated":
                counts.updated += 1
            else:
                counts.unchanged += 1
    return counts


async def publish_pending(
    factory: async_sessionmaker[AsyncSession], queue: QueueClient, *, max_events: int = 200
) -> tuple[int, int]:
    if max_events < 0:
        raise ValueError("max_events must be nonnegative")
    published = failed = 0
    # Keep row locks through XADD and the marking transaction. A crash after XADD
    # can redeliver, with the same event_id, on the next pass.
    async with factory.begin() as session:
        jobs = (
            (
                await session.execute(
                    select(Job)
                    .where(Job.event_published_at.is_(None))
                    .order_by(Job.discovered_at, Job.id)
                    .limit(max_events)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for job in jobs:
            event = JobDiscoveredEvent(
                event_id=job.id,
                payload=JobDiscoveredPayload(
                    job_id=job.id,
                    ats=job.ats,
                    external_id=job.external_id,
                    company_slug=job.company_slug,
                    title=job.title,
                ),
            )
            try:
                await queue.publish(STREAM, event)
            except Exception as exc:
                failed += 1
                logger.warning(
                    "discovery_publish_failed",
                    extra={"job_id": str(job.id), "error_type": type(exc).__name__},
                )
                continue
            job.event_published_at = func.now()
            published += 1
    return published, failed
