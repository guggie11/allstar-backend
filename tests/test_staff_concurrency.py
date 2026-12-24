"""Postgres-only concurrency test for Coach & pegawai, bagian A (/api/v1/training/staff).

Same reasoning as tests/test_family_concurrency.py: SQLite has no real second
connection, so this race needs two actual connections hitting the real
unique constraint on staff_members.user_id. Skipped unless PG_CONCURRENCY_URL
is set; point it at a throwaway database (never `t`, never allstar-* containers):

    # first, migrate the throwaway db to head:
    DATABASE_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/sc_conc \\
        SECRET_KEY=$(python3 -c "print('x'*48)") uv run alembic upgrade head
    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/sc_conc \\
        uv run pytest tests/test_staff_concurrency.py -q -s

Every row this file creates is deleted again at teardown, by exact id.
"""
import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.training import staff as staff_service
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.core.seed import seed_roles
from app.models.staff import StaffMember
from app.models.user import User
from app.schemas.training import StaffUpdate

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


@pytest.fixture
def widen_the_link_race_window():
    """Force two concurrent links to really overlap past _link_account's
    pre-check, so staff_members.user_id's unique index (not luck) is what
    decides the loser.
    """
    orig = staff_service._link_account

    async def _slow(db, email, exclude_staff_id, name):
        out = await orig(db, email, exclude_staff_id, name)
        await asyncio.sleep(0.2)
        return out

    with patch.object(staff_service, "_link_account", new=_slow):
        yield


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "staff_ids": []}

    yield Session, made

    async with Session() as s:
        await s.execute(delete(StaffMember).where(StaffMember.id.in_(made["staff_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


@pytest.mark.asyncio
async def test_two_staff_linking_the_same_account_exactly_one_wins(pg_setup, widen_the_link_race_window):
    Session, made = pg_setup
    target_email = f"staffconc-{uuid.uuid4().hex[:10]}@example.com"
    async with Session() as s:
        target = User(
            id=uuid.uuid4(), name="Akun Konkuren", email=target_email,
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s1 = StaffMember(id=uuid.uuid4(), name="Pegawai A", job="admin_ops", status="active")
        s2 = StaffMember(id=uuid.uuid4(), name="Pegawai B", job="admin_ops", status="active")
        s.add_all([target, s1, s2])
        await s.commit()
        made["user_ids"].append(target.id)
        made["staff_ids"].extend([s1.id, s2.id])

    async def _link(staff_id):
        async with Session() as s:
            changed, token = await staff_service.update_staff(s, staff_id, StaffUpdate(account_email=target_email))
            return changed, token

    results = await asyncio.gather(_outcome(_link(s1.id)), _outcome(_link(s2.id)))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "ACCOUNT_TAKEN"

    async with Session() as s:
        rows = (
            await s.execute(select(StaffMember.id).where(StaffMember.user_id == target.id))
        ).scalars().all()
        assert len(rows) == 1, f"two staff hold the same linked account: {rows}"


@pytest.mark.asyncio
async def test_two_new_staff_created_with_the_same_account_exactly_one_wins(pg_setup, widen_the_link_race_window):
    """Same race, but through create() (StaffCreate.account_email on a brand
    new staff row) instead of update_staff() linking an existing one."""
    from app.schemas.training import StaffCreate

    Session, made = pg_setup
    target_email = f"staffconc-{uuid.uuid4().hex[:10]}@example.com"
    async with Session() as s:
        target = User(
            id=uuid.uuid4(), name="Akun Konkuren 2", email=target_email,
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(target)
        await s.commit()
        made["user_ids"].append(target.id)

    async def _create(name):
        async with Session() as s:
            body = StaffCreate(name=name, job="admin_ops", account_email=target_email)
            staff_id, token = await staff_service.create(s, body)
            made["staff_ids"].append(staff_id)
            return staff_id, token

    results = await asyncio.gather(_outcome(_create("Pegawai C")), _outcome(_create("Pegawai D")))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "ACCOUNT_TAKEN"

    async with Session() as s:
        rows = (
            await s.execute(select(StaffMember.id).where(StaffMember.user_id == target.id))
        ).scalars().all()
        assert len(rows) == 1, f"two staff hold the same linked account: {rows}"


@pytest.mark.asyncio
async def test_two_new_staff_creating_the_same_brand_new_email_exactly_one_wins(
    pg_setup, widen_the_link_race_window,
):
    """Contract: a race between two creates with the same NEW email (no
    account exists yet) must leave exactly one account (users.email is
    unique), with the loser getting a clean 409 — never a 500."""
    from app.schemas.training import StaffCreate

    Session, made = pg_setup
    new_email = f"staffconc-new-{uuid.uuid4().hex[:10]}@example.com"
    async with Session() as s:
        await seed_roles(s)

    async def _create(name):
        async with Session() as s:
            body = StaffCreate(name=name, job="admin_ops", account_email=new_email)
            staff_id, token = await staff_service.create(s, body)
            made["staff_ids"].append(staff_id)
            return staff_id, token

    results = await asyncio.gather(_outcome(_create("Pegawai E")), _outcome(_create("Pegawai F")))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "CONFLICT"

    async with Session() as s:
        users = (
            await s.execute(select(User).where(func.lower(User.email) == new_email))
        ).scalars().all()
        assert len(users) == 1, f"two accounts created for the same new email: {users}"
        made["user_ids"].append(users[0].id)
        rows = (
            await s.execute(select(StaffMember.id).where(StaffMember.user_id == users[0].id))
        ).scalars().all()
        assert len(rows) == 1
