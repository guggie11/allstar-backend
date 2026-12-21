"""Postgres-only concurrency tests for Profil anak, Tahap 1 (/api/v1/family).

Same reasoning as tests/test_registration_concurrency.py: SQLite has no real
second connection, so these races need two actual connections on actual row
locks / unique constraints. Skipped unless PG_CONCURRENCY_URL is set; point
it at a throwaway database (never `t`, never a container named allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/pa_conc \\
        uv run pytest tests/test_family_concurrency.py -q -s

Every row this file creates is deleted again at teardown, by exact id.
"""
import asyncio
import os
import uuid
from datetime import date
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.family import service
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.models.family import AthleteContact
from app.models.registration import Athlete, RegistrantProfile, RegistrationConsent
from app.models.training import Program, Venue
from app.models.user import User
from app.schemas.family import ContactIn

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


@pytest.fixture
def widen_the_order_race_window():
    """Force two concurrent add_contact calls to really overlap past the
    pre-check, so uq_athlete_contacts_emergency_order (not luck) is what
    decides the loser.
    """
    orig = service._check_order_conflict

    async def _slow(db, athlete, order, exclude_id=None):
        out = await orig(db, athlete, order, exclude_id=exclude_id)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_check_order_conflict", new=_slow):
        yield


@pytest.fixture
def widen_the_count_race_window():
    """Force two concurrent add_contact calls to both read the same contact
    count before either inserts, so the FOR UPDATE lock on the athlete row
    (not luck) is what serializes them.
    """
    orig = service._contact_count

    async def _slow(db, athlete_id):
        out = await orig(db, athlete_id)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_contact_count", new=_slow):
        yield


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "program_ids": [], "venue_ids": []}

    yield Session, made

    async with Session() as s:
        athlete_ids = [a for a, in (await s.execute(
            select(Athlete.id).where(Athlete.account_id.in_(made["user_ids"]))
        ))]
        await s.execute(delete(AthleteContact).where(AthleteContact.athlete_id.in_(athlete_ids)))
        await s.execute(delete(RegistrationConsent).where(RegistrationConsent.athlete_id.in_(athlete_ids)))
        await s.execute(delete(Athlete).where(Athlete.id.in_(athlete_ids)))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(Venue).where(Venue.id.in_(made["venue_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _make_registrant(Session, made, *, emergency_same_as_account=True):
    async with Session() as s:
        venue = Venue(id=uuid.uuid4(), name=f"FamConc venue {uuid.uuid4().hex[:6]}")
        prog = Program(id=uuid.uuid4(), name=f"FamConc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
        s.add_all([venue, prog])
        await s.flush()
        user = User(
            id=uuid.uuid4(), name="Orang Tua Konkuren", email=f"famconc-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(user)
        await s.flush()
        s.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
        athlete = Athlete(
            id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Anak Konkuren {uuid.uuid4().hex[:6]}",
            birth_date=date(2016, 5, 2), sex="L", experience="none", gear="advice", program_id=prog.id,
            status="pending", reg_no=f"REG-FAMCONC-{uuid.uuid4().hex[:6]}", media_consent=False,
            emergency_same_as_account=emergency_same_as_account,
        )
        s.add(athlete)
        await s.commit()
        made["user_ids"].append(user.id)
        made["program_ids"].append(prog.id)
        made["venue_ids"].append(venue.id)
        await s.refresh(athlete)
        return user, athlete


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


# ── 1. Two concurrent updates to the same emergency_order ───────────────────

@pytest.mark.asyncio
async def test_two_concurrent_updates_to_the_same_order_exactly_one_wins(pg_setup, widen_the_order_race_window):
    """update_contact has no row lock (unlike add_contact's cap check, test 2
    below) — this is what actually exercises the SAVEPOINT + IntegrityError
    catch: two pre-existing contacts both moved to emergency_order=1 at once.
    """
    Session, made = pg_setup
    # emergency_same_as_account=False: order 1 is a real, free slot to race for.
    user, athlete = await _make_registrant(Session, made, emergency_same_as_account=False)
    async with Session() as s:
        u = await s.get(User, user.id)
        c1 = await service.add_contact(s, u, athlete.id, ContactIn(name="Nenek Ani", relation="Nenek", phone="081200000001"))
        c2 = await service.add_contact(s, u, athlete.id, ContactIn(name="Nenek Budi", relation="Nenek", phone="081200000002"))

    async def _update(contact_id, name):
        async with Session() as s:
            u = await s.get(User, user.id)
            body = ContactIn(name=name, relation="Nenek", phone="081200000003", emergency_order=1)
            return await service.update_contact(s, u, athlete.id, contact_id, body)

    results = await asyncio.gather(_outcome(_update(c1.id, "Nenek Ani")), _outcome(_update(c2.id, "Nenek Budi")))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "CONTACT_ORDER_TAKEN"

    async with Session() as s:
        rows = (
            await s.execute(
                select(AthleteContact).where(AthleteContact.athlete_id == athlete.id, AthleteContact.emergency_order == 1)
            )
        ).scalars().all()
        assert len(rows) == 1, f"two contacts hold emergency_order 1: {rows}"


# ── 2. Two concurrent adds at the 6-contact cap ──────────────────────────────

@pytest.mark.asyncio
async def test_two_concurrent_adds_at_the_cap_exactly_one_wins(pg_setup, widen_the_count_race_window):
    Session, made = pg_setup
    user, athlete = await _make_registrant(Session, made)
    async with Session() as s:
        u = await s.get(User, user.id)
        for i in range(5):
            await service.add_contact(
                s, u, athlete.id, ContactIn(name=f"Kontak {i}", relation="Paman", phone="081200000002"),
            )

    async def _add(name):
        async with Session() as s:
            u = await s.get(User, user.id)
            body = ContactIn(name=name, relation="Bibi", phone="081200000003")
            return await service.add_contact(s, u, athlete.id, body)

    results = await asyncio.gather(_outcome(_add("Kontak 6")), _outcome(_add("Kontak 7")))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "CONTACT_LIMIT"

    async with Session() as s:
        count = len((
            await s.execute(select(AthleteContact.id).where(AthleteContact.athlete_id == athlete.id))
        ).all())
        assert count == 6, f"the cap let {count} contacts through, not 6"
