"""S3-compatible StorageClient using boto3 behind ``asyncio.to_thread``."""

from __future__ import annotations

import asyncio
from typing import Any

import boto3
from botocore.config import Config

from storage.base import StorageClient, validate_object_key


class S3StorageClient(StorageClient):
    """Async S3 storage client compatible with MinIO, Cloudflare R2, and AWS S3."""

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None = None,
        public_endpoint_url: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        region_name: str = "us-east-1",
        client: Any | None = None,
    ) -> None:
        if not bucket:
            raise ValueError("bucket must be non-empty.")
        self.bucket = bucket
        self._client = client or boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region_name,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
            ),
        )
        self._signer = self._client
        if public_endpoint_url and client is None:
            self._signer = boto3.client(
                "s3",
                endpoint_url=public_endpoint_url,
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
                region_name=region_name,
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
            )

    def _put_object(self, key: str, data: bytes, content_type: str) -> None:
        self._client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )

    def _get_object(self, key: str) -> bytes:
        response = self._client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        try:
            return bytes(body.read())
        finally:
            body.close()

    def _presign_get(self, key: str, expires_in_seconds: int) -> str:
        return str(
            self._signer.generate_presigned_url(
                ClientMethod="get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=expires_in_seconds,
            )
        )

    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        safe_key = validate_object_key(key)
        await asyncio.to_thread(self._put_object, safe_key, data, content_type)
        return safe_key

    async def download_bytes(self, key: str) -> bytes:
        safe_key = validate_object_key(key)
        return await asyncio.to_thread(self._get_object, safe_key)

    async def get_presigned_url(
        self,
        key: str,
        *,
        expires_in_seconds: int = 3600,
    ) -> str:
        safe_key = validate_object_key(key)
        if expires_in_seconds < 1:
            raise ValueError("expires_in_seconds must be >= 1.")
        return await asyncio.to_thread(self._presign_get, safe_key, expires_in_seconds)
