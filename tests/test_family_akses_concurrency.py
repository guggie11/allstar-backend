"""Postgres-only concurrency test for Keluarga & akses, Tahap 2: accepting an
invitation twice at once (/api/v1/family/invitations/accept/new).

Same reasoning as tests/test_family_concurrency.py and
tests/test_registration_concurrency.py: SQLite has no real second connection,
so this race needs two actual connections and `_lock_valid_invitation`'s real
`SELECT ... FOR UPDATE` on the invitation row. Skipped unless
PG_CONCURRENCY_URL is set; point it at a throwaway database (never `t`, never
a container named allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/fk_conc \\
        uv run pytest tests/test_family_akses_concurrency.py -q -s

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
from app.core.seed import seed_roles
from app.models.family import FamilyInvitation
from app.models.registration import RegistrantProfile
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "invitation_ids": []}

    yield Session, made

    async with Session() as s:
        accepted_ids = [u for u, in (
            await s.execute(select(FamilyInvitation.accepted_user_id).where(
                FamilyInvitation.id.in_(made["invitation_ids"]), FamilyInvitation.accepted_user_id.is_not(None),
            ))
        )]
        await s.execute(delete(FamilyInvitation).where(FamilyInvitation.id.in_(made["invitation_ids"])))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"] + accepted_ids)))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"] + accepted_ids)))
        await s.commit()
    await engine.dispose()


async def _make_owner_with_invitation(Session, made):
    async with Session() as s:
        await seed_roles(s)
        owner = User(
            id=uuid.uuid4(), name="Ayah Konkuren", email=f"fkconc-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(owner)
        await s.flush()
        s.add(RegistrantProfile(user_id=owner.id, kind="parent", phone="081234567890", relation="Ayah"))
        raw = secrets.token_urlsafe(32)
        inv = FamilyInvitation(
            id=uuid.uuid4(), owner_id=owner.id, invited_by=owner.id,
            email=f"fkconc-ibu-{uuid.uuid4().hex[:10]}@example.com", relation="Ibu",
            token_hash=sha256_hex(raw), status="pending",
            expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
        )
        s.add(inv)
        await s.commit()
        made["user_ids"].append(owner.id)
        made["invitation_ids"].append(inv.id)
        await s.refresh(inv)
        return owner, inv, raw


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


@pytest.mark.asyncio
async def test_two_concurrent_accepts_of_the_same_token_exactly_one_wins(pg_setup):
    """The invitation's row lock (`_lock_valid_invitation`'s SELECT ... FOR
    UPDATE), not luck, must decide this: two real connections racing
    `accept_new` on the same token, only one may create a linked account.
    """
    Session, made = pg_setup
    owner, inv, raw = await _make_owner_with_invitation(Session, made)

    async def _accept(name, phone):
        async with Session() as s:
            return await service.accept_new(s, raw, name, phone, "Rahasia#2026")

    results = await asyncio.gather(
        _outcome(_accept("Ibu Satu", "081200000001")), _outcome(_accept("Ibu Dua", "081200000002")),
    )
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "INVITATION_INVALID"

    async with Session() as s:
        linked = (
            await s.execute(select(RegistrantProfile).where(RegistrantProfile.family_owner_id == owner.id))
        ).scalars().all()
        assert len(linked) == 1, f"two accounts ended up linked to the same family: {linked}"
