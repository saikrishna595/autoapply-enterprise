"""API configuration extending the Phase 1A database settings."""

from __future__ import annotations

from pydantic import Field

from db import Settings


class APISettings(Settings):
    """Runtime settings for the FastAPI service."""

    # Auth: DevHeaderAuth is strictly opt-in and forbidden when APP_ENV != 'local'.
    dev_auth_enabled: bool = False
    supabase_jwks_url: str | None = None
    supabase_jwt_aud: str = "authenticated"
    supabase_jwt_iss: str | None = None
    cors_origins: str = "http://localhost:3000"
    s3_public_endpoint_url: str | None = None

    # Upload validation
    max_resume_bytes: int = Field(default=10 * 1024 * 1024, ge=1)

    # Pagination
    default_page_size: int = Field(default=20, ge=1, le=100)
    max_page_size: int = Field(default=100, ge=1, le=500)

    # Redis Streams queue reliability defaults
    queue_min_idle_ms: int = Field(default=30_000, ge=0)
    queue_max_retries: int = Field(default=3, ge=1)
