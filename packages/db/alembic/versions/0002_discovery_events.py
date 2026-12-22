"""Track unpublished discovery events and grant the discovery role access."""

import os

import sqlalchemy as sa
from alembic import op

from db.config import ROLE_NAME_PATTERN

revision = "0002_discovery_events"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def discovery_role() -> str:
    role = os.environ.get("DISCOVERY_DB_ROLE", "autoapply_discovery")
    if not ROLE_NAME_PATTERN.fullmatch(role) or len(role) > 63:
        raise RuntimeError("DISCOVERY_DB_ROLE must be a valid SQL identifier")
    if role == os.environ.get("APP_DB_ROLE"):
        raise RuntimeError("Discovery and application roles must differ")
    return role


def upgrade() -> None:
    role = discovery_role()
    op.execute(
        f"""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
          RAISE EXCEPTION 'Discovery role {role} does not exist; run the role bootstrap first';
        END IF;
        END $$"""
    )
    op.add_column("jobs", sa.Column("event_published_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE jobs SET event_published_at = now()")
    op.create_index(
        "ix_jobs_unpublished_discovered_at",
        "jobs",
        ["discovered_at", "id"],
        postgresql_where=sa.text("event_published_at IS NULL"),
    )
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {quoted}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON jobs TO {quoted}")


def downgrade() -> None:
    role = discovery_role()
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"REVOKE SELECT, INSERT, UPDATE ON jobs FROM {quoted}")
    op.drop_index("ix_jobs_unpublished_discovered_at", table_name="jobs")
    op.drop_column("jobs", "event_published_at")
