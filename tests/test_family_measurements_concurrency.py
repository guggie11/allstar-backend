"""Postgres-only concurrency tests for Komposisi tubuh (desain v6, papan 3.5).

Same reasoning as tests/test_family_races_concurrency.py: SQLite has no real
second connection, so this race needs two actual connections on the real
unique constraint. Skipped unless PG_CONCURRENCY_URL is set, pointed at a
MIGRATED throwaway database (never `t`, never allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tk_komposisi \\
        uv run pytest tests/test_family_measurements_concurrency.py -q -s

Every row this file creates is deleted again at teardown, by exact id.
"""
import asyncio
import os
import uuid
from datetime import date

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.family import service
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.models.family import AthleteMeasurement
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import Program, Venue
from app.models.user import User
from app.schemas.family import MeasurementIn

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "program_ids": [], "venue_ids": [], "athlete_ids": []}

    yield Session, made

    async with Session() as s:
        athlete_ids = made["athlete_ids"]
        await s.execute(delete(AthleteMeasurement).where(AthleteMeasurement.athlete_id.in_(athlete_ids)))
        await s.execute(delete(Athlete).where(Athlete.id.in_(athlete_ids)))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(Venue).where(Venue.id.in_(made["venue_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _make_registrant(Session, made):
    async with Session() as s:
        venue = Venue(id=uuid.uuid4(), name=f"FamMeasConc venue {uuid.uuid4().hex[:6]}")
        prog = Program(id=uuid.uuid4(), name=f"FamMeasConc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
        s.add_all([venue, prog])
        await s.flush()
        user = User(
            id=uuid.uuid4(), name="Orang Tua Konkuren", email=f"fammeasconc-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(user)
        await s.flush()
        s.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
        athlete = Athlete(
            id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Anak Konkuren {uuid.uuid4().hex[:6]}",
            birth_date=date(2016, 5, 2), sex="L", experience="none", gear="advice", program_id=prog.id,
            status="pending", reg_no=f"REG-FMC-{uuid.uuid4().hex[:6]}", media_consent=False,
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


# ── Two concurrent POSTs for the same date: one 201 + one 409 ───────────────

@pytest.mark.asyncio
async def test_two_concurrent_reports_same_date_one_created_one_conflicts(pg_setup):
    Session, made = pg_setup
    user, athlete = await _make_registrant(Session, made)

    async def _report(weight_kg):
        async with Session() as s:
            u = await s.get(User, user.id)
            body = MeasurementIn(date="2026-07-12", weight_kg=weight_kg)
            return await service.add_measurement(s, u, athlete.id, body)

    results = await asyncio.gather(_outcome(_report(26.1)), _outcome(_report(26.3)))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "MEASUREMENT_DATE_EXISTS"

    async with Session() as s:
        rows = (
            await s.execute(select(AthleteMeasurement).where(AthleteMeasurement.athlete_id == athlete.id))
        ).scalars().all()
        assert len(rows) == 1, f"exactly one measurement must have landed: {rows}"
