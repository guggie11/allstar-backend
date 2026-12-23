"""Postgres-only concurrency test for Keluarga & akses: revoke_family_member.

Same reasoning as tests/test_family_files_concurrency.py: SQLite has no real
second connection, so this race needs two actual connections on an actual row
lock. Skipped unless PG_CONCURRENCY_URL is set, pointed at a MIGRATED
throwaway database (never `t`, never a container named allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tc_revoke \\
        uv run pytest tests/test_family_revoke_concurrency.py -q -s

Every row this file creates is deleted again at teardown, by exact id.
"""
import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.registration import service
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.models.notification import Notification
from app.models.registration import RegistrantProfile
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


@pytest.fixture
def widen_the_revoke_lock_window():
    """Force the first concurrent revoke to hold the profile FOR UPDATE lock
    (acquired in _lock_family_profile) a little longer, so the second request
    really has to wait on the lock — not just lose by being slower anyway —
    before it re-reads the first's committed `family_owner_id=None` and gets
    FAMILY_MEMBER_NOT_FOUND instead of a second "akses dicabut" notification.
    """
    orig = service._lock_family_profile

    async def _slow(db, user_id):
        out = await orig(db, user_id)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_lock_family_profile", new=_slow):
        yield


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": []}

    yield Session, made

    async with Session() as s:
        await s.execute(delete(Notification).where(Notification.user_id.in_(made["user_ids"])))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _make_family(Session, made):
    """An owner + one linked second parent (contract §D1 shape), no athlete needed."""
    async with Session() as s:
        owner = User(
            id=uuid.uuid4(), name="Pemilik Konkuren", email=f"famrevokeconc-owner-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        linked = User(
            id=uuid.uuid4(), name="Ibu Konkuren", email=f"famrevokeconc-linked-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add_all([owner, linked])
        await s.flush()
        s.add(RegistrantProfile(user_id=owner.id, kind="parent", phone="081234567890", relation="Ayah"))
        s.add(RegistrantProfile(
            user_id=linked.id, kind="parent", phone="081234567891", relation="Ibu", family_owner_id=owner.id,
        ))
        await s.commit()
        made["user_ids"].extend([owner.id, linked.id])
        return owner, linked


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


# ── Two quick clicks on the same member: exactly one revoke, one notification ─

@pytest.mark.asyncio
async def test_two_concurrent_revokes_of_the_same_member_leave_one_revoke(pg_setup, widen_the_revoke_lock_window):
    Session, made = pg_setup
    owner, linked = await _make_family(Session, made)

    async def _revoke():
        async with Session() as s:
            return await service.revoke_family_member(s, owner.id, linked.id)

    results = await asyncio.gather(_outcome(_revoke()), _outcome(_revoke()))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "FAMILY_MEMBER_NOT_FOUND"

    async with Session() as s:
        profile = await s.get(RegistrantProfile, linked.id)
        assert profile.family_owner_id is None

        notifs = (
            await s.execute(select(Notification).where(Notification.user_id == linked.id))
        ).scalars().all()
        assert len(notifs) == 1, f"two revokes produced {len(notifs)} notifications, not 1: {notifs}"
