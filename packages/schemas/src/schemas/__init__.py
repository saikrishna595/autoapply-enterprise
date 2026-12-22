"""Shared Pydantic v2 schemas."""

from schemas.api import (
    ApplicationResponse,
    ApplicationStatus,
    ATSName,
    HealthResponse,
    JobResponse,
    Page,
    ReadyResponse,
    ResumeResponse,
    UserCreateRequest,
    UserProfile,
    UserResponse,
)
from schemas.events import (
    ApplicationTaskEvent,
    ApplicationTaskPayload,
    EventEnvelope,
    JobDiscoveredEvent,
    JobDiscoveredPayload,
    RawEventEnvelope,
)

__version__ = "0.1.0"

__all__ = [
    "ATSName",
    "ApplicationResponse",
    "ApplicationStatus",
    "ApplicationTaskEvent",
    "ApplicationTaskPayload",
    "EventEnvelope",
    "HealthResponse",
    "JobDiscoveredEvent",
    "JobDiscoveredPayload",
    "JobResponse",
    "Page",
    "RawEventEnvelope",
    "ReadyResponse",
    "ResumeResponse",
    "UserCreateRequest",
    "UserProfile",
    "UserResponse",
    "__version__",
]
