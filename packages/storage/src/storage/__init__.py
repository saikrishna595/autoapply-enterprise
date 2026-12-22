"""Async object storage abstraction and S3/MinIO/R2 client."""

from storage.base import StorageClient, build_resume_key, validate_object_key
from storage.s3 import S3StorageClient

__version__ = "0.1.0"

__all__ = [
    "S3StorageClient",
    "StorageClient",
    "__version__",
    "build_resume_key",
    "validate_object_key",
]
