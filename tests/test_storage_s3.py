"""S3StorageClient tests against MinIO."""

from __future__ import annotations

import uuid

import boto3
import pytest
from botocore.config import Config

from db import Settings
from storage import S3StorageClient, build_resume_key, validate_object_key


def test_build_resume_key_is_tenant_scoped() -> None:
    tenant_id = uuid.uuid4()
    key1 = build_resume_key(tenant_id)
    key2 = build_resume_key(tenant_id)
    assert key1.startswith(f"tenants/{tenant_id}/resumes/")
    assert key1.endswith(".pdf")
    assert key1 != key2


@pytest.mark.parametrize("bad_key", ["", "/abs/key.pdf", "tenants/../secret.pdf"])
def test_validate_object_key_rejects_unsafe_keys(bad_key: str) -> None:
    with pytest.raises(ValueError):
        validate_object_key(bad_key)


async def test_s3_storage_round_trip_against_minio(settings: Settings) -> None:
    tenant_id = uuid.uuid4()
    key = build_resume_key(tenant_id)
    payload = b"%PDF-1.7\n%test-storage-round-trip\n"

    storage = S3StorageClient(
        bucket=settings.s3_bucket,
        endpoint_url=settings.s3_endpoint_url,
        access_key_id=settings.s3_access_key_id,
        secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
    )
    raw_s3 = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )

    try:
        stored_key = await storage.upload_bytes(key, payload, content_type="application/pdf")
        assert stored_key == key

        downloaded = await storage.download_bytes(key)
        assert downloaded == payload

        url = await storage.get_presigned_url(key, expires_in_seconds=60)
        assert key in url
        assert "X-Amz-Signature=" in url
    finally:
        raw_s3.delete_object(Bucket=settings.s3_bucket, Key=key)
