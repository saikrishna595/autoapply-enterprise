"""Add restricted application claiming and worker access."""

import os

from alembic import op

from db.config import ROLE_NAME_PATTERN

revision = "0004_worker"
down_revision = "0003_matcher"
branch_labels = None
depends_on = None


def role_name() -> str:
    role = os.environ.get("WORKER_DB_ROLE", "autoapply_worker")
    others = [os.environ.get(k) for k in ("APP_DB_ROLE", "DISCOVERY_DB_ROLE", "MATCHER_DB_ROLE")]
    if not ROLE_NAME_PATTERN.fullmatch(role) or len(role) > 63 or role in others:
        raise RuntimeError("WORKER_DB_ROLE must be a distinct valid role identifier")
    return role


def upgrade() -> None:
    role = role_name()
    op.execute(f"""DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN
      RAISE EXCEPTION 'Worker role {role} does not exist; run bootstrap first';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user
                   AND (rolsuper OR rolbypassrls)) THEN
      RAISE EXCEPTION 'Migration owner must bypass FORCE RLS for application claiming';
    END IF;
    END $$""")
    op.execute("""CREATE INDEX IF NOT EXISTS ix_user_qa_cache_embedding_hnsw
        ON user_qa_cache USING hnsw (question_embedding vector_cosine_ops)""")
    op.execute("""CREATE FUNCTION public.claim_next_application()
        RETURNS TABLE(application_id uuid, tenant_id uuid)
        LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
        UPDATE public.applications AS a SET status = 'applying'
        WHERE a.id = (
          SELECT q.id FROM public.applications AS q WHERE q.status = 'queued'
          ORDER BY q.created_at, q.id FOR UPDATE SKIP LOCKED LIMIT 1
        )
        RETURNING a.id, a.tenant_id
        $$""")
    op.execute("REVOKE ALL ON FUNCTION public.claim_next_application() FROM PUBLIC")
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {quoted}")
    op.execute(f"GRANT SELECT ON jobs, users, resumes TO {quoted}")
    op.execute(f"GRANT SELECT, UPDATE ON applications TO {quoted}")
    op.execute(f"GRANT SELECT, INSERT ON user_qa_cache TO {quoted}")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.claim_next_application() TO {quoted}")


def downgrade() -> None:
    role = op.get_bind().dialect.identifier_preparer.quote(role_name())
    op.execute("DROP FUNCTION public.claim_next_application()")
    op.execute(f"REVOKE SELECT ON jobs, users, resumes FROM {role}")
    op.execute(f"REVOKE SELECT, UPDATE ON applications FROM {role}")
    op.execute(f"REVOKE SELECT, INSERT ON user_qa_cache FROM {role}")
    op.execute("DROP INDEX IF EXISTS ix_user_qa_cache_embedding_hnsw")
