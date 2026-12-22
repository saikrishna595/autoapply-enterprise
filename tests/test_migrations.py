"""Test Alembic migration lifecycle on a completely empty database."""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.pool import NullPool

from conftest import replace_db_name, run_alembic
from db import Settings, build_engine


async def test_alembic_upgrade_downgrade_upgrade_on_empty_db(settings: Settings) -> None:
    """alembic upgrade head -> downgrade base -> upgrade head must succeed on an empty DB."""
    temp_db_name = f"autoapply_mig_test_{uuid.uuid4().hex[:8]}"
    admin_url = replace_db_name(settings.migration_database_url, "postgres")
    temp_url = replace_db_name(settings.migration_database_url, temp_db_name)

    admin_engine = build_engine(admin_url, poolclass=NullPool, disable_prepared_statements=True)
    temp_engine = build_engine(temp_url, poolclass=NullPool, disable_prepared_statements=True)

    try:
        # CREATE DATABASE cannot run inside a transaction block.
        async with admin_engine.connect() as conn:
            autocommit_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit_conn.execute(text(f'CREATE DATABASE "{temp_db_name}"'))

        env_overrides = {
            "MIGRATION_DATABASE_URL": temp_url,
            "APP_DB_ROLE": settings.app_db_role,
        }

        # 1. Missing role fails with a clear error message.
        missing_role = run_alembic(
            "upgrade",
            "head",
            env_overrides={
                "MIGRATION_DATABASE_URL": temp_url,
                "APP_DB_ROLE": "nonexistent_role_xyz",
            },
        )
        assert missing_role.returncode != 0
        assert "nonexistent_role_xyz" in (missing_role.stdout + missing_role.stderr)
        assert "does not exist" in (missing_role.stdout + missing_role.stderr)

        # 2. First upgrade head on empty DB succeeds.
        up1 = run_alembic("upgrade", "head", env_overrides=env_overrides)
        assert up1.returncode == 0, f"First upgrade failed:\n{up1.stdout}\n{up1.stderr}"

        expected_tables = {
            "users", "resumes", "jobs", "applications", "user_qa_cache", "processed_events"
        }
        async with temp_engine.connect() as conn:
            res = await conn.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                )
            )
            assert expected_tables == {row[0] for row in res.fetchall()}

            # Verify HNSW index on jobs.embedding
            idx_res = await conn.execute(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' AND indexname = 'ix_jobs_embedding_hnsw'"
                )
            )
            indexdef = idx_res.scalar_one()
            assert "hnsw" in indexdef.lower()
            assert "vector_cosine_ops" in indexdef.lower()

        # 3. Downgrade to base drops all application tables and triggers.
        down = run_alembic("downgrade", "base", env_overrides=env_overrides)
        assert down.returncode == 0, f"Downgrade failed:\n{down.stdout}\n{down.stderr}"

        async with temp_engine.connect() as conn:
            res = await conn.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                )
            )
            assert set() == {row[0] for row in res.fetchall()}

        # 4. Second upgrade head succeeds cleanly.
        up2 = run_alembic("upgrade", "head", env_overrides=env_overrides)
        assert up2.returncode == 0, f"Second upgrade failed:\n{up2.stdout}\n{up2.stderr}"

        async with temp_engine.connect() as conn:
            res = await conn.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                )
            )
            assert expected_tables == {row[0] for row in res.fetchall()}
    finally:
        await temp_engine.dispose()
        async with admin_engine.connect() as conn:
            autocommit_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit_conn.execute(
                text(
                    f"""
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = '{temp_db_name}' AND pid <> pg_backend_pid()
                    """
                )
            )
            await autocommit_conn.execute(text(f'DROP DATABASE IF EXISTS "{temp_db_name}"'))
        await admin_engine.dispose()
