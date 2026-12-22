"""Auth provider interface and implementations.

Security rule: NEVER trust a client-supplied tenant id outside local dev.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod

from fastapi import HTTPException, Request, status

from api.config import APISettings
from api.logging_config import tenant_id_var


class AuthProvider(ABC):
    """Verifies an incoming request and returns the authenticated tenant UUID."""

    @abstractmethod
    async def get_tenant_id(self, request: Request) -> uuid.UUID:
        """Return the verified tenant UUID for ``request`` or raise HTTPException."""


class DevHeaderAuth(AuthProvider):
    """Local-development-only auth provider reading ``X-Tenant-Id``.

    Startup MUST refuse to enable this provider when ``APP_ENV != 'local'``.
    """

    header_name = "X-Tenant-Id"

    async def get_tenant_id(self, request: Request) -> uuid.UUID:
        raw = request.headers.get(self.header_name, "").strip()
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Missing {self.header_name} header.",
            )
        try:
            tenant_uuid = uuid.UUID(raw)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid {self.header_name} header; expected UUID.",
            ) from exc

        tenant_id_var.set(str(tenant_uuid))
        return tenant_uuid


class SupabaseJWTAuth(AuthProvider):
    """Stub for production Supabase Auth JWT verification.

    Intended verification steps (to be implemented when wiring Supabase Auth):
        1. Extract Bearer token from the ``Authorization`` header (reject if absent).
        2. Verify cryptographic signature using the Supabase project's JWKS
           (asymmetric RS256/ES256 preferred) or configured JWT secret.
        3. Validate ``iss`` (project Auth issuer URL), ``aud`` (e.g. ``authenticated``),
           and ``exp`` (with minimal clock skew leeway).
        4. Extract the verified tenant UUID from the token claims (``sub`` in Phase 1
           single-user tenancy, or an explicit tenant claim in future multi-user orgs).
        5. Never fall back to ``X-Tenant-Id`` or any unverified client header.
    """

    async def get_tenant_id(self, request: Request) -> uuid.UUID:
        raise NotImplementedError(
            "SupabaseJWTAuth is a stub. Verify JWT signature, audience, expiry, "
            "and extract tenant id from verified claims."
        )


def build_auth_provider(settings: APISettings) -> AuthProvider:
    """Build the active auth provider and refuse unsafe configurations."""
    if settings.dev_auth_enabled:
        if settings.app_env != "local":
            raise RuntimeError(
                "Refusing to start: DevHeaderAuth (DEV_AUTH_ENABLED=true) cannot be "
                f"enabled when APP_ENV={settings.app_env!r}. Only APP_ENV='local' is allowed."
            )
        return DevHeaderAuth()
    return SupabaseJWTAuth()
