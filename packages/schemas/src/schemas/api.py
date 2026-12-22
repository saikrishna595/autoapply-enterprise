"""Domain profile and API DTO schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ApplicationStatus = Literal[
    "queued",
    "applying",
    "applied",
    "needs_action",
    "failed",
    "skipped",
]
ATSName = Literal["greenhouse", "lever", "ashby"]


class UserProfile(BaseModel):
    """Structured applicant profile stored in ``users.profile_json``."""

    model_config = ConfigDict(extra="allow")

    headline: str | None = None
    phone: str | None = None
    location: str | None = None
    linkedin_url: str | None = None
    github_url: str | None = None
    portfolio_url: str | None = None
    work_authorization: str | None = None
    requires_sponsorship: bool | None = None
    years_experience: int | None = Field(default=None, ge=0, le=80)
    target_roles: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    preferred_locations: list[str] = Field(default_factory=list)
    remote_ok: bool = True
    skills: list[str] = Field(default_factory=list)


class UserCreateRequest(BaseModel):
    """DEV-ONLY user creation payload."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    full_name: str = Field(min_length=1, max_length=200)
    profile_json: dict[str, Any] = Field(default_factory=dict)


class UserResponse(BaseModel):
    """Public representation of the authenticated user."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str
    profile_json: dict[str, Any]
    created_at: datetime


class ResumeResponse(BaseModel):
    """Resume metadata returned by the API (omits raw parsed text and embeddings)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    s3_key: str
    embedding_model: str | None = None
    is_primary: bool
    created_at: datetime


class JobResponse(BaseModel):
    """Global discovered job DTO."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ats: ATSName
    external_id: str
    company_slug: str
    title: str
    location: str
    url: str
    description: str
    content_hash: str
    embedding_model: str | None = None
    discovered_at: datetime
    updated_at: datetime


class ApplicationResponse(BaseModel):
    """Tenant-scoped application DTO (omits sensitive answers payload by default)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    job_id: uuid.UUID
    resume_id: uuid.UUID
    status: ApplicationStatus
    match_score: float | None = None
    screenshot_s3_key: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class Page[T](BaseModel):
    """Generic pagination envelope returned by list endpoints."""

    items: list[T]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    has_next: bool


class HealthResponse(BaseModel):
    """Liveness probe response."""

    status: Literal["ok"] = "ok"


class ReadyResponse(BaseModel):
    """Readiness probe response detailing downstream dependency checks."""

    status: Literal["ready", "degraded"]
    checks: dict[str, bool]
