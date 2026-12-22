"""autoapply HTTP API package."""

from api.auth import AuthProvider, DevHeaderAuth, SupabaseJWTAuth, build_auth_provider
from api.config import APISettings
from api.main import create_app

__version__ = "0.1.0"

__all__ = [
    "APISettings",
    "AuthProvider",
    "DevHeaderAuth",
    "SupabaseJWTAuth",
    "__version__",
    "build_auth_provider",
    "create_app",
]
