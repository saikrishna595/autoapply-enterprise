"""Shared event envelope and domain events."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class EventEnvelope[PayloadT: BaseModel](BaseModel):
    """Standard queue event envelope.

    Phase 2 note: deduplication by ``event_id`` is NOT implemented yet.
    Consumers MUST tolerate at-least-once redelivery.
    """

    model_config = ConfigDict(extra="forbid")

    event_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    type: str
    schema_version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    payload: PayloadT


class RawEventEnvelope(EventEnvelope[dict[str, Any]]):
    """Untyped event envelope used by generic queue transports."""

    payload: dict[str, Any] = Field(default_factory=dict)


class JobDiscoveredPayload(BaseModel):
    """Payload emitted when a job posting is discovered or updated."""

    model_config = ConfigDict(extra="forbid")

    job_id: uuid.UUID
    ats: Literal["greenhouse", "lever", "ashby"]
    external_id: str
    company_slug: str
    content_hash: str


class JobDiscoveredEvent(EventEnvelope[JobDiscoveredPayload]):
    """Event emitted for newly discovered jobs."""

    type: Literal["job.discovered"] = "job.discovered"
    schema_version: int = Field(default=1, ge=1)
    payload: JobDiscoveredPayload


class ApplicationTaskPayload(BaseModel):
    """Payload requesting processing of a tenant-scoped job application."""

    model_config = ConfigDict(extra="forbid")

    application_id: uuid.UUID
    tenant_id: uuid.UUID
    job_id: uuid.UUID
    resume_id: uuid.UUID
    dry_run: bool = True


class ApplicationTaskEvent(EventEnvelope[ApplicationTaskPayload]):
    """Event enqueued to drive an auto-apply worker task."""

    type: Literal["application.task"] = "application.task"
    schema_version: int = Field(default=1, ge=1)
    payload: ApplicationTaskPayload
