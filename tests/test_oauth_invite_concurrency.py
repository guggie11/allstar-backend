"""Postgres-only concurrency test: two Google callbacks racing one family invitation.

Same reasoning as tests/test_family_concurrency.py: SQLite has no real second
connection, so this race needs two actual connections on the actual row lock
(_lock_invitation_row's FOR UPDATE). Skipped unless PG_CONCURRENCY_URL is set,
point it at a throwaway database (never `t`, never a container named allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/ttu_ug \\
        uv run pytest tests/test_oauth_invite_concurrency.py -q -s

Every row this file creates is deleted again at teardown, by exact id.
"""
import asyncio
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.family import service
from app.core.exceptions import AppException
from app.core.security import hash_password, sha256_hex
from app.models.family import FamilyInvitation
from app.models.notification import Notification
from app.models.registration import RegistrantProfile
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "invitation_ids": []}

    from app.core.seed import seed_roles

    async with Session() as s:
        await seed_roles(s)

    yield Session, made

    async with Session() as s:
        await s.execute(delete(Notification).where(Notification.user_id.in_(made["user_ids"])))
        await s.execute(delete(FamilyInvitation).where(FamilyInvitation.id.in_(made["invitation_ids"])))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _owner_and_invitation(Session, made):
    async with Session() as s:
        owner = User(
            id=uuid.uuid4(), name="Pemilik Konkuren", email=f"ugconc-owner-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(owner)
        await s.flush()
        s.add(RegistrantProfile(user_id=owner.id, kind="parent", phone="081234567890", relation="Ayah"))
        raw = secrets.token_urlsafe(32)
        inv = FamilyInvitation(
            id=uuid.uuid4(), owner_id=owner.id, invited_by=owner.id,
            email=f"ugconc-invited-{uuid.uuid4().hex[:10]}@example.com", relation="Ibu",
            token_hash=sha256_hex(raw), status="pending",
            expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
        )
        s.add(inv)
        await s.commit()
        made["user_ids"].append(owner.id)
        made["invitation_ids"].append(inv.id)
        await s.refresh(inv)
        return owner, inv


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


@pytest.mark.asyncio
async def test_two_concurrent_google_callbacks_for_one_family_invitation_exactly_one_wins(pg_setup):
    """The exact race undangan-google.md asks for: two browser tabs finishing

    Google sign-in for the SAME family invitation at once. _lock_invitation_row's
    FOR UPDATE must serialize them — one accepts, the other gets INVITATION_INVALID,
    never two accounts linked to the same invitation.
    """
    Session, made = pg_setup
    owner, inv = await _owner_and_invitation(Session, made)

    async def _accept(name, oauth_id):
        async with Session() as s:
            user = await service.accept_google(s, inv.id, inv.email, name, oauth_id)
            made["user_ids"].append(user.id)
            return user

    results = await asyncio.gather(
        _outcome(_accept("Sari Satu", "g-race-1")), _outcome(_accept("Sari Dua", "g-race-2")),
    )
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "INVITATION_INVALID"

    async with Session() as s:
        row = await s.get(FamilyInvitation, inv.id)
        assert row.status == "accepted"
        linked = (
            await s.execute(select(RegistrantProfile).where(RegistrantProfile.family_owner_id == owner.id))
        ).scalars().all()
        assert len(linked) == 1, f"two accounts ended up linked to the same invitation: {linked}"

