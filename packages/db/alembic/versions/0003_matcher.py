"""Add matcher event tracking and restricted tenant enumeration."""

import os

import sqlalchemy as sa
from alembic import op

from db.config import ROLE_NAME_PATTERN

revision = "0003_matcher"
down_revision = "0002_discovery_events"
branch_labels = None
depends_on = None


def role_name() -> str:
    role = os.environ.get("MATCHER_DB_ROLE", "autoapply_matcher")
    others = [os.environ.get(k) for k in ("APP_DB_ROLE", "DISCOVERY_DB_ROLE", "WORKER_DB_ROLE")]
    if not ROLE_NAME_PATTERN.fullmatch(role) or len(role) > 63 or role in others:
        raise RuntimeError("MATCHER_DB_ROLE must be a distinct valid role identifier")
    return role


def upgrade() -> None:
    role = role_name()
    op.execute(f"""DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
      RAISE EXCEPTION 'Matcher role {role} does not exist; run bootstrap first';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user
                   AND (rolsuper OR rolbypassrls)) THEN
      RAISE EXCEPTION 'Migration owner must bypass FORCE RLS for tenant enumeration';
    END IF;
    END $$""")
    op.create_table(
        "processed_events",
        sa.Column("consumer_group", sa.Text(), primary_key=True),
        sa.Column("event_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "processed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute("""CREATE FUNCTION public.list_active_tenant_ids() RETURNS SETOF uuid
        LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
        AS $$ SELECT id FROM public.users $$""")
    op.execute("REVOKE ALL ON FUNCTION public.list_active_tenant_ids() FROM PUBLIC")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {quoted}")
    op.execute(f"GRANT SELECT ON jobs, users, resumes TO {quoted}")
    op.execute(f"GRANT SELECT, INSERT ON applications, processed_events TO {quoted}")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.list_active_tenant_ids() TO {quoted}")


def downgrade() -> None:
    op.execute("DROP FUNCTION public.list_active_tenant_ids()")
    op.drop_table("processed_events")
    role = op.get_bind().dialect.identifier_preparer.quote(role_name())
    op.execute(f"REVOKE SELECT ON jobs, users, resumes FROM {role}")
    op.execute(f"REVOKE SELECT, INSERT ON applications FROM {role}")
