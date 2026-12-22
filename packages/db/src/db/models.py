"""SQLAlchemy 2.0 ORM models for Phase 1A.

Tenancy note:
    In Phase 1, ``tenant == user``: every tenant-scoped table stores
    ``tenant_id`` referencing ``users.id``, and PostgreSQL Row-Level Security
    (RLS) isolates each user's rows via ``current_setting('app.current_tenant_id', true)``.

Foreign key ON DELETE behaviors:
    - ``resumes.tenant_id -> users.id``: ON DELETE CASCADE (removing a user removes their resumes)
    - ``applications.tenant_id -> users.id``: ON DELETE CASCADE
    - ``applications.job_id -> jobs.id``: ON DELETE RESTRICT (jobs with applications cannot be
      deleted silently)
    - ``applications.(tenant_id, resume_id) -> resumes.(tenant_id, id)``: ON DELETE NO ACTION
      (blocks deleting a resume still referenced by applications, while allowing a
      ``DELETE FROM users`` statement to cascade both ``resumes`` and ``applications`` cleanly)
    - ``user_qa_cache.tenant_id -> users.id``: ON DELETE CASCADE
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base

EMBEDDING_DIM = 768

ATS_VALUES = ("greenhouse", "lever", "ashby")
APPLICATION_STATUS_VALUES = (
    "queued",
    "applying",
    "applied",
    "needs_action",
    "failed",
    "skipped",
)


class User(Base):
    """User account row. In Phase 1, ``users.id`` is the tenant identifier."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    profile_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class Resume(Base):
    """Tenant-scoped resume metadata, parsed text, and embedding."""

    __tablename__ = "resumes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_resumes_tenant_id_id"),
        Index(
            "uq_resumes_one_primary_per_tenant",
            "tenant_id",
            unique=True,
            postgresql_where=text("is_primary IS TRUE"),
        ),
        Index("ix_resumes_tenant_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE", name="fk_resumes_tenant_id_users"),
        nullable=False,
    )
    s3_key: Mapped[str] = mapped_column(Text, nullable=False)
    parsed_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM), nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_primary: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class Job(Base):
    """Global discovered job posting (NOT tenant-scoped, NO RLS; app role SELECT only)."""

    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("ats", "external_id", name="uq_jobs_ats_external_id"),
        CheckConstraint(
            "ats IN ('greenhouse', 'lever', 'ashby')",
            name="ats_allowed",
        ),
        Index("ix_jobs_content_hash", "content_hash"),
        Index("ix_jobs_discovered_at", "discovered_at"),
        Index(
            "ix_jobs_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    ats: Mapped[str] = mapped_column(Text, nullable=False)
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    company_slug: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    location: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    event_published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM), nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class Application(Base):
    """Tenant-scoped job application linked to a job and same-tenant resume."""

    __tablename__ = "applications"
    __table_args__ = (
        UniqueConstraint("tenant_id", "job_id", name="uq_applications_tenant_id_job_id"),
        ForeignKeyConstraint(
            ["tenant_id", "resume_id"],
            ["resumes.tenant_id", "resumes.id"],
            ondelete="NO ACTION",
            name="fk_applications_tenant_resume_resumes",
        ),
        CheckConstraint(
            "status IN ('queued', 'applying', 'applied', 'needs_action', 'failed', 'skipped')",
            name="status_allowed",
        ),
        Index("ix_applications_tenant_status", "tenant_id", "status"),
        Index("ix_applications_tenant_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE", name="fk_applications_tenant_id_users"),
        nullable=False,
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="RESTRICT", name="fk_applications_job_id_jobs"),
        nullable=False,
    )
    resume_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'queued'"),
    )
    match_score: Mapped[float | None] = mapped_column(Float(precision=53), nullable=True)
    screenshot_s3_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    answers_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class UserQACache(Base):
    """Tenant-scoped cached Q&A pairs and embeddings for application forms."""

    __tablename__ = "user_qa_cache"
    __table_args__ = (Index("ix_user_qa_cache_tenant_created_at", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE", name="fk_user_qa_cache_tenant_id_users"),
        nullable=False,
    )
    question_text: Mapped[str] = mapped_column(Text, nullable=False)
    question_embedding: Mapped[list[float]] = mapped_column(
        Vector(EMBEDDING_DIM),
        nullable=False,
    )
    answer_text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class ProcessedEvent(Base):
    """A completed event for a particular consumer group."""

    __tablename__ = "processed_events"

    consumer_group: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
