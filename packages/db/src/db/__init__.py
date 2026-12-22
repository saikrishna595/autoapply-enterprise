"""Database package exports."""

from db.base import Base
from db.config import DiscoverySettings, Settings, get_settings, normalize_asyncpg_url
from db.models import (
    APPLICATION_STATUS_VALUES,
    ATS_VALUES,
    EMBEDDING_DIM,
    Application,
    Job,
    Resume,
    User,
    UserQACache,
)
from db.session import build_engine, build_session_factory, create_user, tenant_session

__version__ = "0.1.0"

__all__ = [
    "APPLICATION_STATUS_VALUES",
    "ATS_VALUES",
    "Application",
    "Base",
    "EMBEDDING_DIM",
    "DiscoverySettings",
    "Job",
    "Resume",
    "Settings",
    "User",
    "UserQACache",
    "__version__",
    "build_engine",
    "build_session_factory",
    "create_user",
    "get_settings",
    "normalize_asyncpg_url",
    "tenant_session",
]
