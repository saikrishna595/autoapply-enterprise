"""Async object storage abstraction and tenant-scoped key helpers."""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod


def build_resume_key(tenant_id: uuid.UUID | str) -> str:
    """Generate an immutable, tenant-scoped resume object key.

    Never accepts or embeds a client-supplied filename.
    """
    tenant_uuid = tenant_id if isinstance(tenant_id, uuid.UUID) else uuid.UUID(str(tenant_id))
    return f"tenants/{tenant_uuid}/resumes/{uuid.uuid4()}.pdf"


def validate_object_key(key: str) -> str:
    """Reject empty, absolute, or path-traversal object keys."""
    if not key or key.startswith("/") or ".." in key.split("/"):
        raise ValueError(f"Invalid object storage key: {key!r}")
    return key


class StorageClient(ABC):
    """Abstract async object storage interface."""

    @abstractmethod
    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Upload raw bytes to ``key`` and return the stored object key."""

    @abstractmethod
    async def download_bytes(self, key: str) -> bytes:
        """Download and return raw bytes stored at ``key``."""

    @abstractmethod
    async def get_presigned_url(
        self,
        key: str,
        *,
        expires_in_seconds: int = 3600,
    ) -> str:
        """Generate a temporary pre-signed GET URL for ``key``."""
