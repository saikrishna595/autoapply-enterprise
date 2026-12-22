"""Auth provider interface and implementations.

Security rule: NEVER trust a client-supplied tenant id outside local dev.
"""

from __future__ import annotations

import asyncio
import uuid
from abc import ABC, abstractmethod

import jwt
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
    """Verify asymmetric Supabase access tokens against the configured JWKS."""

    def __init__(
        self,
        jwks_url: str | None = None,
        audience: str = "authenticated",
        issuer: str | None = None,
        key_resolver=None,
    ) -> None:
        self.audience = audience
        self.issuer = issuer
        self._resolver = key_resolver
        if jwks_url and key_resolver is None:
            client = jwt.PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=300, timeout=5)
            self._resolver = lambda token: client.get_signing_key_from_jwt(token).key

    async def get_tenant_id(self, request: Request) -> uuid.UUID:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token or not self._resolver or not self.issuer:
            raise HTTPException(status_code=401, detail="Invalid access token")
        try:

            def verify():
                key = self._resolver(token)
                return jwt.decode(
                    token,
                    key,
                    algorithms=["RS256", "ES256"],
                    audience=self.audience,
                    issuer=self.issuer,
                    options={"require": ["exp", "iss", "aud", "sub"]},
                )

            claims = await asyncio.to_thread(verify)
            tenant = uuid.UUID(claims["sub"])
        except (jwt.PyJWTError, ValueError, TypeError, KeyError, OSError):
            raise HTTPException(status_code=401, detail="Invalid access token") from None
        tenant_id_var.set(str(tenant))
        return tenant


def build_auth_provider(settings: APISettings) -> AuthProvider:
    """Build the active auth provider and refuse unsafe configurations."""
    if settings.dev_auth_enabled:
        if settings.app_env != "local":
            raise RuntimeError(
                "Refusing to start: DevHeaderAuth (DEV_AUTH_ENABLED=true) cannot be "
                f"enabled when APP_ENV={settings.app_env!r}. Only APP_ENV='local' is allowed."
            )
        return DevHeaderAuth()
    return SupabaseJWTAuth(
        settings.supabase_jwks_url, settings.supabase_jwt_aud, settings.supabase_jwt_iss
    )
