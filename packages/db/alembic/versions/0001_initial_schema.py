"""Initial schema: extensions, core tables, indexes, triggers, RLS, and least-privilege grants.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-19 00:00:00.000000

Tenancy note:
    In Phase 1, tenant == user. Tenant-scoped tables store ``tenant_id`` FK to
    ``users.id`` and enforce isolation via ENABLE + FORCE ROW LEVEL SECURITY.

Role bootstrap note:
    This migration NEVER creates roles or contains passwords. It verifies that
    ``APP_DB_ROLE`` already exists (created via ``infra/postgres-init`` locally
    or the Supabase SQL Editor in production) and fails clearly if missing.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

from db.config import ROLE_NAME_PATTERN
from db.models import EMBEDDING_DIM

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _get_app_db_role() -> str:
    role = os.environ.get("APP_DB_ROLE", "").strip()
    if not role:
        raise RuntimeError(
            "APP_DB_ROLE environment variable must be set before running migrations."
        )
    if not ROLE_NAME_PATTERN.match(role):
        raise RuntimeError(
            f"APP_DB_ROLE must be a valid unquoted SQL identifier, got {role!r}."
        )
    return role


def upgrade() -> None:
    app_role = _get_app_db_role()

    # Fail loudly and clearly if the application role has not been bootstrapped yet.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{app_role}') THEN
                RAISE EXCEPTION
                    'Application role "%" does not exist. Create it first via '
                    'infra/postgres-init/01-create-app-role.sh (local Docker) or '
                    'the SQL Editor (Supabase), then re-run migrations.',
                    '{app_role}';
            END IF;
        END
        $$;
        """
    )

    # Required extensions
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    # updated_at trigger function
    op.execute(
        """
        CREATE OR REPLACE FUNCTION set_updated_at()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )

    # users (Phase 1: tenant == user)
    op.create_table(
        "users",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("full_name", sa.Text(), nullable=False),
        sa.Column(
            "profile_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )

    # resumes (tenant-scoped)
    op.create_table(
        "resumes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("s3_key", sa.Text(), nullable=False),
        sa.Column("parsed_text", sa.Text(), nullable=True),
        sa.Column("embedding", Vector(EMBEDDING_DIM), nullable=True),
        sa.Column("embedding_model", sa.Text(), nullable=True),
        sa.Column(
            "is_primary",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["users.id"],
            name="fk_resumes_tenant_id_users",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_resumes"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_resumes_tenant_id_id"),
    )
    op.create_index(
        "uq_resumes_one_primary_per_tenant",
        "resumes",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("is_primary IS TRUE"),
    )
    op.create_index(
        "ix_resumes_tenant_created_at",
        "resumes",
        ["tenant_id", "created_at"],
        unique=False,
    )

    # jobs (global, NOT tenant-scoped, NO RLS)
    op.create_table(
        "jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("ats", sa.Text(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("company_slug", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("location", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "raw_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(EMBEDDING_DIM), nullable=True),
        sa.Column("embedding_model", sa.Text(), nullable=True),
        sa.Column(
            "discovered_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "ats IN ('greenhouse', 'lever', 'ashby')",
            name="ck_jobs_ats_allowed",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_jobs"),
        sa.UniqueConstraint("ats", "external_id", name="uq_jobs_ats_external_id"),
    )
    op.create_index("ix_jobs_content_hash", "jobs", ["content_hash"], unique=False)
    op.create_index("ix_jobs_discovered_at", "jobs", ["discovered_at"], unique=False)
    op.create_index(
        "ix_jobs_embedding_hnsw",
        "jobs",
        ["embedding"],
        unique=False,
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )

    # applications (tenant-scoped; composite FK enforces same-tenant resume)
    op.create_table(
        "applications",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("resume_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'queued'"),
            nullable=False,
        ),
        sa.Column("match_score", sa.Float(precision=53), nullable=True),
        sa.Column("screenshot_s3_key", sa.Text(), nullable=True),
        sa.Column(
            "answers_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'applying', 'applied', 'needs_action', 'failed', 'skipped')",
            name="ck_applications_status_allowed",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["users.id"],
            name="fk_applications_tenant_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
            name="fk_applications_job_id_jobs",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "resume_id"],
            ["resumes.tenant_id", "resumes.id"],
            name="fk_applications_tenant_resume_resumes",
            ondelete="NO ACTION",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_applications"),
        sa.UniqueConstraint("tenant_id", "job_id", name="uq_applications_tenant_id_job_id"),
    )
    op.create_index(
        "ix_applications_tenant_status",
        "applications",
        ["tenant_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_applications_tenant_created_at",
        "applications",
        ["tenant_id", "created_at"],
        unique=False,
    )

    # user_qa_cache (tenant-scoped)
    op.create_table(
        "user_qa_cache",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("question_text", sa.Text(), nullable=False),
        sa.Column("question_embedding", Vector(EMBEDDING_DIM), nullable=False),
        sa.Column("answer_text", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["users.id"],
            name="fk_user_qa_cache_tenant_id_users",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_user_qa_cache"),
    )
    op.create_index(
        "ix_user_qa_cache_tenant_created_at",
        "user_qa_cache",
        ["tenant_id", "created_at"],
        unique=False,
    )

    # Triggers maintaining updated_at on jobs and applications
    op.execute(
        """
        CREATE TRIGGER trg_jobs_set_updated_at
        BEFORE UPDATE ON jobs
        FOR EACH ROW
        EXECUTE FUNCTION set_updated_at()
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_applications_set_updated_at
        BEFORE UPDATE ON applications
        FOR EACH ROW
        EXECUTE FUNCTION set_updated_at()
        """
    )

    # Row-Level Security: ENABLE + FORCE on all tenant-scoped tables (NOT on jobs).
    # NULLIF(..., '') guards against empty string after session reset on poolers.
    op.execute("ALTER TABLE users ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE users FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY users_tenant_isolation ON users
        USING (id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
        WITH CHECK (id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
        """
    )

    for table in ("resumes", "applications", "user_qa_cache"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY {table}_tenant_isolation ON {table}
            USING (
                tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
            )
            WITH CHECK (
                tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
            )
            """
        )

    # Least-privilege grants for the runtime application role.
    # app_role is strictly validated against ROLE_NAME_PATTERN.
    op.execute(f"GRANT USAGE ON SCHEMA public TO {app_role}")
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON "
        f"users, resumes, applications, user_qa_cache TO {app_role}"
    )
    op.execute(f"GRANT SELECT ON jobs TO {app_role}")
    op.execute(f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON jobs FROM {app_role}")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_applications_set_updated_at ON applications")
    op.execute("DROP TRIGGER IF EXISTS trg_jobs_set_updated_at ON jobs")

    for table in ("user_qa_cache", "applications", "resumes", "users"):
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table}")

    op.drop_table("user_qa_cache")
    op.drop_table("applications")
    op.drop_table("jobs")
    op.drop_table("resumes")
    op.drop_table("users")

    op.execute("DROP FUNCTION IF EXISTS set_updated_at()")
    # Note: vector and pgcrypto extensions and APP_DB_ROLE are intentionally
    # NOT dropped on downgrade (managed outside schema migrations / Supabase).
