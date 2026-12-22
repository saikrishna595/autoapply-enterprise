"""JWT verification and tenant scoped API extensions."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException, Request

from api import APISettings, SupabaseJWTAuth, create_app
from db import Application, tenant_session


@pytest.mark.unit
async def test_jwt_verification():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    tenant = uuid.uuid4()
    issuer = "https://example.test/auth/v1"
    provider = SupabaseJWTAuth(issuer=issuer, key_resolver=lambda _: private.public_key())
    claims = {
        "sub": str(tenant),
        "iss": issuer,
        "aud": "authenticated",
        "exp": datetime.now(UTC) + timedelta(minutes=5),
    }

    async def verify(token):
        request = Request(
            {"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}
        )
        return await provider.get_tenant_id(request)

    assert await verify(jwt.encode(claims, private, algorithm="RS256")) == tenant
    invalid = [
        (dict(claims, exp=datetime.now(UTC) - timedelta(seconds=1)), private),
        (dict(claims, aud="other"), private),
        ({k: v for k, v in claims.items() if k != "sub"}, private),
        (claims, other),
    ]
    for payload, key in invalid:
        with pytest.raises(HTTPException) as exc:
            await verify(jwt.encode(payload, key, algorithm="RS256"))
        assert exc.value.status_code == 401


async def test_profile_filter_screenshot_retry(
    settings, app_engine, owner_session_factory, seeded_tenants
):
    a, b = seeded_tenants["user_a_id"], seeded_tenants["user_b_id"]
    app_id = seeded_tenants["app_a_id"]
    async with tenant_session(owner_session_factory, a) as session:
        app_row = await session.get(Application, app_id)
        app_row.status = "failed"
        app_row.screenshot_s3_key = f"tenants/{a}/screenshots/{app_id}.png"

    class Storage:
        async def get_presigned_url(self, key, *, expires_in_seconds):
            assert str(a) in key and expires_in_seconds == 300
            return "https://example.test/signed"

    cfg = APISettings(
        _env_file=None,
        app_db_role=settings.app_db_role,
        database_url=settings.database_url,
        dev_auth_enabled=True,
        app_env="local",
    )
    app = create_app(cfg, engine=app_engine, storage_client=Storage())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ha, hb = {"X-Tenant-Id": str(a)}, {"X-Tenant-Id": str(b)}
            response = await client.patch("/me", headers=ha, json={"target_roles": ["Engineer"]})
            assert response.status_code == 200
            assert response.json()["profile_json"]["target_roles"] == ["Engineer"]
            filtered = await client.get("/applications?status=failed,needs_action", headers=ha)
            assert filtered.status_code == 200 and filtered.json()["total"] == 1
            assert (await client.get("/applications?status=invalid", headers=ha)).status_code == 422
            path = f"/applications/{app_id}"
            assert (await client.get(path + "/screenshot-url", headers=hb)).status_code == 404
            assert (
                (await client.get(path + "/screenshot-url", headers=ha))
                .json()["url"]
                .startswith("https:")
            )
            assert (await client.post(path + "/retry", headers=hb)).status_code == 404
            assert (await client.post(path + "/retry", headers=ha)).json()["status"] == "queued"
            assert (await client.post(path + "/retry", headers=ha)).status_code == 409
