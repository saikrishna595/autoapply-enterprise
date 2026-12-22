"""RLS tenant isolation, role privilege, create_user, and DB integrity tests.

Every assertion runs through the runtime application role (``app_session_factory``).
The owner connection is used strictly by fixtures for seeding/cleanup.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import zero_vector
from db import Application, Job, Resume, User, UserQACache, create_user, tenant_session


async def test_app_role_cannot_bypass_rls(
    app_session_factory: async_sessionmaker[AsyncSession],
    db_role_name: str,
) -> None:
    """The runtime role must have LOGIN, NOSUPERUSER, NOBYPASSRLS, NOCREATEROLE."""
    async with app_session_factory() as session:
        async with session.begin():
            role_row = (
                await session.execute(
                    text(
                        """
                        SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreaterole
                        FROM pg_roles
                        WHERE rolname = current_user
                        """
                    )
                )
            ).one()
            current_user = (await session.execute(text("SELECT current_user"))).scalar_one()

    assert current_user == db_role_name
    assert role_row.rolcanlogin is True
    assert role_row.rolsuper is False
    assert role_row.rolbypassrls is False
    assert role_row.rolcreaterole is False

    # Verify RLS is ENABLED and FORCED on every tenant-scoped table, and OFF on jobs.
    async with app_session_factory() as session:
        async with session.begin():
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relname IN (
                              'users', 'resumes', 'applications', 'user_qa_cache', 'jobs'
                          )
                        """
                    )
                )
            ).all()
    rls_map = {r.relname: (r.relrowsecurity, r.relforcerowsecurity) for r in rows}
    for table in ("users", "resumes", "applications", "user_qa_cache"):
        assert rls_map[table] == (True, True), f"Expected ENABLE+FORCE RLS on {table}"
    assert rls_map["jobs"] == (False, False), "jobs must not have RLS enabled"


async def test_unset_tenant_fails_closed(
    app_session_factory: async_sessionmaker[AsyncSession],
    seeded_tenants: dict[str, object],
) -> None:
    """Without app.current_tenant_id set, RLS returns zero rows for tenant-scoped tables."""
    async with app_session_factory() as session:
        async with session.begin():
            assert (await session.execute(select(User))).scalars().all() == []
            assert (await session.execute(select(Resume))).scalars().all() == []
            assert (await session.execute(select(Application))).scalars().all() == []
            assert (await session.execute(select(UserQACache))).scalars().all() == []
            # Global jobs table remains readable.
            jobs = (await session.execute(select(Job))).scalars().all()
            assert any(j.id == seeded_tenants["job_id"] for j in jobs)


async def test_tenant_a_cannot_read_or_write_tenant_b_data(
    app_session_factory: async_sessionmaker[AsyncSession],
    seeded_tenants: dict[str, object],
) -> None:
    """Tenant A cannot read, update, delete, or insert rows belonging to Tenant B."""
    user_a_id = seeded_tenants["user_a_id"]
    user_b_id = seeded_tenants["user_b_id"]
    resume_a_id = seeded_tenants["resume_a_id"]
    resume_b_id = seeded_tenants["resume_b_id"]
    job_id = seeded_tenants["job_id"]
    app_a_id = seeded_tenants["app_a_id"]
    app_b_id = seeded_tenants["app_b_id"]
    qa_a_id = seeded_tenants["qa_a_id"]
    qa_b_id = seeded_tenants["qa_b_id"]

    # READ isolation across all 4 tenant-scoped tables
    async with tenant_session(app_session_factory, user_a_id) as session:
        users = (await session.execute(select(User))).scalars().all()
        resumes = (await session.execute(select(Resume))).scalars().all()
        apps = (await session.execute(select(Application))).scalars().all()
        qas = (await session.execute(select(UserQACache))).scalars().all()

        assert [u.id for u in users] == [user_a_id]
        assert [r.id for r in resumes] == [resume_a_id]
        assert [a.id for a in apps] == [app_a_id]
        assert [q.id for q in qas] == [qa_a_id]

        # UPDATE attempts against Tenant B affect 0 rows
        assert (
            await session.execute(
                text("UPDATE users SET full_name = 'Hacked' WHERE id = :id"),
                {"id": user_b_id},
            )
        ).rowcount == 0
        assert (
            await session.execute(
                text("UPDATE resumes SET parsed_text = 'Hacked' WHERE id = :id"),
                {"id": resume_b_id},
            )
        ).rowcount == 0
        assert (
            await session.execute(
                text("UPDATE applications SET status = 'failed' WHERE id = :id"),
                {"id": app_b_id},
            )
        ).rowcount == 0
        assert (
            await session.execute(
                text("UPDATE user_qa_cache SET answer_text = 'Hacked' WHERE id = :id"),
                {"id": qa_b_id},
            )
        ).rowcount == 0

        # DELETE attempts against Tenant B affect 0 rows
        assert (
            await session.execute(
                text("DELETE FROM user_qa_cache WHERE id = :id"),
                {"id": qa_b_id},
            )
        ).rowcount == 0
        assert (
            await session.execute(
                text("DELETE FROM applications WHERE id = :id"),
                {"id": app_b_id},
            )
        ).rowcount == 0
        assert (
            await session.execute(
                text("DELETE FROM resumes WHERE id = :id"),
                {"id": resume_b_id},
            )
        ).rowcount == 0
        assert (
            await session.execute(
                text("DELETE FROM users WHERE id = :id"),
                {"id": user_b_id},
            )
        ).rowcount == 0

    # INSERT attempts spoofing Tenant B's id are rejected by WITH CHECK
    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(app_session_factory, user_a_id) as session:
            session.add(
                User(
                    id=uuid.uuid4(),
                    email=f"spoof-{uuid.uuid4().hex[:6]}@example.com",
                    full_name="Spoof",
                    profile_json={},
                )
            )
            await session.flush()

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(app_session_factory, user_a_id) as session:
            session.add(
                Resume(
                    tenant_id=user_b_id,
                    s3_key="resumes/spoof.pdf",
                    is_primary=False,
                )
            )
            await session.flush()

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(app_session_factory, user_a_id) as session:
            session.add(
                Application(
                    tenant_id=user_b_id,
                    job_id=job_id,
                    resume_id=resume_b_id,
                    status="queued",
                )
            )
            await session.flush()

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(app_session_factory, user_a_id) as session:
            session.add(
                UserQACache(
                    tenant_id=user_b_id,
                    question_text="Spoof?",
                    question_embedding=zero_vector(0.9),
                    answer_text="Spoof",
                )
            )
            await session.flush()

    # Confirm Tenant B's rows remain completely untouched.
    async with tenant_session(app_session_factory, user_b_id) as session:
        user_b = (await session.execute(select(User))).scalar_one()
        resume_b = (await session.execute(select(Resume))).scalar_one()
        app_b = (await session.execute(select(Application))).scalar_one()
        qa_b = (await session.execute(select(UserQACache))).scalar_one()

        assert user_b.full_name == "Tenant B"
        assert resume_b.parsed_text == "Tenant B resume text"
        assert app_b.status == "queued"
        assert qa_b.answer_text == "Tenant B secret answer"


async def test_application_referencing_other_tenant_resume_is_rejected(
    app_session_factory: async_sessionmaker[AsyncSession],
    owner_session_factory: async_sessionmaker[AsyncSession],
    seeded_tenants: dict[str, object],
) -> None:
    """Composite FK (tenant_id, resume_id) -> resumes(tenant_id, id) blocks cross-tenant links."""
    user_a_id = seeded_tenants["user_a_id"]
    resume_b_id = seeded_tenants["resume_b_id"]
    extra_job_id = uuid.uuid4()

    # Seed a fresh job via owner so UNIQUE(tenant_id, job_id) does not mask the FK error.
    async with owner_session_factory() as session:
        async with session.begin():
            session.add(
                Job(
                    id=extra_job_id,
                    ats="lever",
                    external_id=f"lv-{extra_job_id.hex[:8]}",
                    company_slug="beta",
                    title="Platform Engineer",
                    location="NYC",
                    url=f"https://jobs.lever.co/beta/{extra_job_id.hex[:8]}",
                    description="Platform engineering.",
                    raw_payload={},
                    content_hash=f"hash-{extra_job_id.hex[:8]}",
                )
            )

    try:
        with pytest.raises(IntegrityError):
            async with tenant_session(app_session_factory, user_a_id) as session:
                session.add(
                    Application(
                        tenant_id=user_a_id,
                        job_id=extra_job_id,
                        resume_id=resume_b_id,
                        status="queued",
                    )
                )
                await session.flush()
    finally:
        async with owner_session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("DELETE FROM jobs WHERE id = :jid"),
                    {"jid": extra_job_id},
                )


async def test_jobs_is_select_only_for_app_role(
    app_session_factory: async_sessionmaker[AsyncSession],
    seeded_tenants: dict[str, object],
) -> None:
    """Application role can SELECT jobs but cannot INSERT, UPDATE, or DELETE."""
    job_id = seeded_tenants["job_id"]

    with pytest.raises(ProgrammingError, match="permission denied"):
        async with app_session_factory() as session:
            async with session.begin():
                session.add(
                    Job(
                        ats="ashby",
                        external_id=f"ash-{uuid.uuid4().hex[:8]}",
                        company_slug="gamma",
                        title="Should Fail",
                        location="Remote",
                        url="https://jobs.ashbyhq.com/gamma/1",
                        description="No insert allowed.",
                        raw_payload={},
                        content_hash="abc",
                    )
                )
                await session.flush()

    with pytest.raises(ProgrammingError, match="permission denied"):
        async with app_session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("UPDATE jobs SET title = 'Tampered' WHERE id = :jid"),
                    {"jid": job_id},
                )

    with pytest.raises(ProgrammingError, match="permission denied"):
        async with app_session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("DELETE FROM jobs WHERE id = :jid"),
                    {"jid": job_id},
                )


async def test_create_user_and_self_isolation(
    app_session_factory: async_sessionmaker[AsyncSession],
    owner_session_factory: async_sessionmaker[AsyncSession],
    seeded_tenants: dict[str, object],
) -> None:
    """create_user works under RLS and the new user can read only their own row."""
    email = f"new-user-{uuid.uuid4().hex[:8]}@example.com"
    new_user = await create_user(
        app_session_factory,
        email=email,
        full_name="New User",
        profile_json={"source": "dev"},
    )
    try:
        # New user sees only their own row (not Tenant A or Tenant B).
        async with tenant_session(app_session_factory, new_user.id) as session:
            rows = (await session.execute(select(User))).scalars().all()
            assert [u.id for u in rows] == [new_user.id]
            assert rows[0].email == email

        # Tenant A cannot see the newly created user.
        async with tenant_session(app_session_factory, seeded_tenants["user_a_id"]) as session:
            rows = (await session.execute(select(User))).scalars().all()
            assert new_user.id not in [u.id for u in rows]
    finally:
        async with owner_session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                    {"tid": str(new_user.id)},
                )
                await session.execute(
                    text("DELETE FROM users WHERE id = :tid"),
                    {"tid": new_user.id},
                )


async def test_schema_constraints_and_updated_at_trigger(
    app_session_factory: async_sessionmaker[AsyncSession],
    owner_session_factory: async_sessionmaker[AsyncSession],
    seeded_tenants: dict[str, object],
) -> None:
    """Verify partial unique index, CHECK constraints, and updated_at triggers."""
    user_a_id = seeded_tenants["user_a_id"]
    resume_a_id = seeded_tenants["resume_a_id"]
    app_a_id = seeded_tenants["app_a_id"]
    job_id = seeded_tenants["job_id"]

    # Partial unique index: second is_primary=True resume for same tenant fails.
    with pytest.raises(IntegrityError):
        async with tenant_session(app_session_factory, user_a_id) as session:
            session.add(
                Resume(
                    tenant_id=user_a_id,
                    s3_key="resumes/second-primary.pdf",
                    is_primary=True,
                )
            )
            await session.flush()

    # CHECK constraint on applications.status rejects invalid status.
    with pytest.raises(IntegrityError):
        async with tenant_session(app_session_factory, user_a_id) as session:
            await session.execute(
                text("UPDATE applications SET status = 'invalid_status' WHERE id = :id"),
                {"id": app_a_id},
            )

    # Deleting a resume still referenced by an application is rejected (NO ACTION).
    with pytest.raises(IntegrityError):
        async with tenant_session(app_session_factory, user_a_id) as session:
            await session.execute(
                text("DELETE FROM resumes WHERE id = :id"),
                {"id": resume_a_id},
            )

    # updated_at trigger advances timestamp on applications UPDATE.
    async with tenant_session(app_session_factory, user_a_id) as session:
        before = (
            await session.execute(
                text("SELECT updated_at FROM applications WHERE id = :id"),
                {"id": app_a_id},
            )
        ).scalar_one()

    await asyncio.sleep(0.05)

    async with tenant_session(app_session_factory, user_a_id) as session:
        await session.execute(
            text("UPDATE applications SET status = 'applying' WHERE id = :id"),
            {"id": app_a_id},
        )
        after = (
            await session.execute(
                text("SELECT updated_at FROM applications WHERE id = :id"),
                {"id": app_a_id},
            )
        ).scalar_one()

    assert after > before

    # CHECK constraint on jobs.ats rejects invalid ats (tested via owner role).
    with pytest.raises(IntegrityError):
        async with owner_session_factory() as session:
            async with session.begin():
                session.add(
                    Job(
                        ats="workday",
                        external_id="bad-1",
                        company_slug="acme",
                        title="Bad ATS",
                        location="Remote",
                        url="https://example.com",
                        description="Invalid ats.",
                        raw_payload={},
                        content_hash="xyz",
                    )
                )
                await session.flush()

    # updated_at trigger advances timestamp on jobs UPDATE (tested via owner role).
    async with owner_session_factory() as session:
        async with session.begin():
            job_before = (
                await session.execute(
                    text("SELECT updated_at FROM jobs WHERE id = :id"),
                    {"id": job_id},
                )
            ).scalar_one()

    await asyncio.sleep(0.05)

    async with owner_session_factory() as session:
        async with session.begin():
            await session.execute(
                text("UPDATE jobs SET title = 'Staff Backend Engineer II' WHERE id = :id"),
                {"id": job_id},
            )
            job_after = (
                await session.execute(
                    text("SELECT updated_at FROM jobs WHERE id = :id"),
                    {"id": job_id},
                )
            ).scalar_one()

    assert job_after > job_before
