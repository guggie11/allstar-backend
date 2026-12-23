"""Postgres-only concurrency tests for Riwayat lomba (desain v6, papan 3.6).

Same reasoning as tests/test_family_files_concurrency.py: SQLite has no real
second connection, so these races need two actual connections on actual row
locks / unique constraints. Skipped unless PG_CONCURRENCY_URL is set, pointed
at a MIGRATED throwaway database (never `t`, never allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tl_races \\
        uv run pytest tests/test_family_races_concurrency.py -q -s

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
from app.models.family import AthleteFile, AthleteRace, AthleteRaceResult
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import Program, Venue
from app.models.user import User
from app.schemas.family import RaceResultIn

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


@pytest.fixture
def widen_the_find_or_create_race_window():
    """Force the first concurrent report to hold the athlete FOR UPDATE lock
    a little longer before it looks up an existing race, so the second
    request really has to wait on the lock.
    """
    orig = service._find_race

    async def _slow(db, athlete_id, name_key, race_date_):
        out = await orig(db, athlete_id, name_key, race_date_)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_find_race", new=_slow):
        yield


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "program_ids": [], "venue_ids": [], "athlete_ids": []}

    yield Session, made

    async with Session() as s:
        athlete_ids = made["athlete_ids"]
        race_ids = [
            r for r, in (await s.execute(select(AthleteRace.id).where(AthleteRace.athlete_id.in_(athlete_ids))))
        ]
        await s.execute(delete(AthleteFile).where(AthleteFile.athlete_id.in_(athlete_ids)))
        await s.execute(delete(AthleteRaceResult).where(AthleteRaceResult.race_id.in_(race_ids)))
        await s.execute(delete(AthleteRace).where(AthleteRace.id.in_(race_ids)))
        await s.execute(delete(Athlete).where(Athlete.id.in_(athlete_ids)))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(Venue).where(Venue.id.in_(made["venue_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _make_registrant(Session, made):
    async with Session() as s:
        venue = Venue(id=uuid.uuid4(), name=f"FamRaceConc venue {uuid.uuid4().hex[:6]}")
        prog = Program(id=uuid.uuid4(), name=f"FamRaceConc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
        s.add_all([venue, prog])
        await s.flush()
        user = User(
            id=uuid.uuid4(), name="Orang Tua Konkuren", email=f"famraceconc-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(user)
        await s.flush()
        s.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
        athlete = Athlete(
            id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Anak Konkuren {uuid.uuid4().hex[:6]}",
            birth_date=date(2016, 5, 2), sex="L", experience="none", gear="advice", program_id=prog.id,
            status="pending", reg_no=f"REG-FRC-{uuid.uuid4().hex[:6]}", media_consent=False,
        )
        s.add(athlete)
        await s.commit()
        made["user_ids"].append(user.id)
        made["program_ids"].append(prog.id)
        made["venue_ids"].append(venue.id)
        made["athlete_ids"].append(athlete.id)
        await s.refresh(athlete)
        return user, athlete


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


# ── 1. Two concurrent reports for the same new race: one race, two results ──

@pytest.mark.asyncio
async def test_two_concurrent_reports_for_a_new_race_leave_one_race_two_results(
    pg_setup, widen_the_find_or_create_race_window,
):
    Session, made = pg_setup
    user, athlete = await _make_registrant(Session, made)

    async def _report(event, seconds):
        async with Session() as s:
            u = await s.get(User, user.id)
            body = RaceResultIn(
                name="Kejuaraan Antarklub Konkuren", date="2026-11-29", event=event, time_seconds=seconds,
            )
            return await service.add_race_result(s, u, athlete.id, body)

    results = await asyncio.gather(_outcome(_report("sprint_200", 24.8)), _outcome(_report("m500", 64.2)))
    statuses = [r[0] for r in results]
    assert statuses == ["ok", "ok"], results

    async with Session() as s:
        races = (await s.execute(select(AthleteRace).where(AthleteRace.athlete_id == athlete.id))).scalars().all()
        assert len(races) == 1, f"two races for the same report: {races}"
        race_results = (
            await s.execute(select(AthleteRaceResult).where(AthleteRaceResult.race_id == races[0].id))
        ).scalars().all()
        assert len(race_results) == 2, f"expected two results on the one race: {race_results}"


# ── 2. Same event twice concurrently: one 201 + one 409 ─────────────────────

@pytest.mark.asyncio
async def test_same_event_twice_concurrently_one_created_one_conflicts(pg_setup, widen_the_find_or_create_race_window):
    Session, made = pg_setup
    user, athlete = await _make_registrant(Session, made)

    async def _report():
        async with Session() as s:
            u = await s.get(User, user.id)
            body = RaceResultIn(name="Kejuaraan Antarklub Konkuren 2", date="2026-11-29", event="sprint_200", time_seconds=24.8)
            return await service.add_race_result(s, u, athlete.id, body)

    results = await asyncio.gather(_outcome(_report()), _outcome(_report()))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "RACE_EVENT_EXISTS"

    async with Session() as s:
        races = (await s.execute(select(AthleteRace).where(AthleteRace.athlete_id == athlete.id))).scalars().all()
        assert len(races) == 1
        race_results = (
            await s.execute(select(AthleteRaceResult.id).where(AthleteRaceResult.race_id == races[0].id))
        ).all()
        assert len(race_results) == 1, f"the loser's result must not have landed: {race_results}"
