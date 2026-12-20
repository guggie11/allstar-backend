"""Postgres-only concurrency tests for the admin registration review.

SQLite (the rest of the suite) ignores `FOR UPDATE` and has no real second
connection, so none of this can be exercised there — it needs two actual
connections racing on actual row locks. Skipped unless PG_CONCURRENCY_URL is
set; point it at the local tr-pg:

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:t@127.0.0.1:55433/t \
        uv run pytest tests/test_registration_concurrency.py -q -s

Every row this file creates is deleted again at teardown, by exact id — this
runs against the shared tr-pg, not a disposable test database.
"""
import asyncio
import os
import uuid
from datetime import time, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.registration import service
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.models.coach import CoachProfile
from app.models.registration import Athlete, RegistrantProfile, TrialSession
from app.models.training import Program, ProgramSlot, Venue
from app.models.user import User
from app.schemas.registration import AttendanceIn, CapacityIn, ScheduleIn, TrialSessionCreate

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against tr-pg")


@pytest.fixture
def widen_the_race_window():
    """Force two coroutines to really overlap inside the critical section.

    Two fast local Postgres round trips can finish one after the other
    without ever truly overlapping even when unlocked — asyncio.gather does
    not guarantee a race, only that both get scheduled. Pausing right after
    the 'read booked count' step (where the bug would read-then-write) widens
    the window so an unlocked implementation reliably overbooks instead of
    passing by luck. With the real lock in place this changes nothing but
    timing: the second caller is still blocked earlier, at FOR UPDATE.
    """
    orig = service._booked_counts

    async def _slow(db, session_ids, exclude=None):
        out = await orig(db, session_ids, exclude=exclude)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_booked_counts", new=_slow):
        yield


@pytest.fixture
def widen_the_duplicate_slot_race_window():
    """Same idea as widen_the_race_window, for create_trial_session's own
    read-then-write: both callers must see 'no duplicate yet' before either
    inserts, or the race never happens and uq_trial_sessions_custom_slot
    would go untested."""
    orig = service._find_duplicate_custom_slot

    async def _slow(db, d, start, end, venue_id):
        out = await orig(db, d, start, end, venue_id)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_find_duplicate_custom_slot", new=_slow):
        yield


@pytest.fixture
async def pg_setup():
    """One engine for the whole test, and teardown that deletes exactly what we made."""
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "program_ids": [], "slot_ids": [], "venue_ids": [], "custom_session_ids": []}

    yield Session, made

    async with Session() as s:
        athlete_ids = [a for a, in (await s.execute(
            select(Athlete.id).where(Athlete.account_id.in_(made["user_ids"]))
        ))]
        await s.execute(delete(Athlete).where(Athlete.id.in_(athlete_ids)))
        await s.execute(delete(TrialSession).where(TrialSession.program_slot_id.in_(made["slot_ids"])))
        await s.execute(delete(TrialSession).where(TrialSession.id.in_(made["custom_session_ids"])))
        await s.execute(delete(CoachProfile).where(CoachProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(made["slot_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(Venue).where(Venue.id.in_(made["venue_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _make_program(Session, made, weekday=6, start=time(10), end=time(14)):
    async with Session() as s:
        venue = Venue(id=uuid.uuid4(), name=f"Conc venue {uuid.uuid4().hex[:6]}")
        prog = Program(id=uuid.uuid4(), name=f"Conc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
        s.add_all([venue, prog])
        await s.flush()
        slot = ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=weekday, start_time=start, end_time=end,
                            venue_id=venue.id)
        s.add(slot)
        await s.commit()
        made["program_ids"].append(prog.id)
        made["slot_ids"].append(slot.id)
        made["venue_ids"].append(venue.id)
        return prog, slot, venue


async def _make_registrant(Session, made, program_id, **kw):
    async with Session() as s:
        user = User(id=uuid.uuid4(), name="Orang Tua Konkuren", email=f"conc-{uuid.uuid4().hex[:10]}@example.com",
                    password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True)
        s.add(user)
        await s.flush()
        s.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
        athlete = Athlete(
            id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Anak Konkuren {uuid.uuid4().hex[:6]}",
            birth_date=service.club_today().replace(year=service.club_today().year - 10), sex="L",
            experience="none", gear="advice", program_id=program_id, status="pending",
            reg_no=f"REG-CONC-{uuid.uuid4().hex[:6]}", submitted_at=service._now(), media_consent=False,
            review_checks={k: True for k in ("data", "setuju", "kontak", "sehat")},
            **kw,
        )
        s.add(athlete)
        await s.commit()
        made["user_ids"].append(user.id)
        await s.refresh(athlete)
        return athlete


async def _make_coach(Session, made):
    async with Session() as s:
        user = User(id=uuid.uuid4(), name="Coach Konkuren", email=f"conc-coach-{uuid.uuid4().hex[:10]}@example.com",
                    password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True)
        s.add(user)
        await s.flush()
        coach = CoachProfile(id=uuid.uuid4(), user_id=user.id, position="coach", status="active")
        s.add(coach)
        await s.commit()
        made["user_ids"].append(user.id)
        await s.refresh(coach)
        return coach


async def _make_custom_session(Session, made, capacity=1, weekday=None):
    """A slot khusus (pendaftaran-slot-khusus.md), tomorrow at a fixed hour."""
    async with Session() as s:
        venue = Venue(id=uuid.uuid4(), name=f"Conc venue custom {uuid.uuid4().hex[:6]}")
        s.add(venue)
        await s.flush()
        d = service.club_today() + timedelta(days=1)
        sess = TrialSession(
            id=uuid.uuid4(), program_slot_id=None, date=d, start_time=time(9, 0), end_time=time(10, 0),
            venue_id=venue.id, capacity=capacity,
        )
        s.add(sess)
        await s.commit()
        made["venue_ids"].append(venue.id)
        made["custom_session_ids"].append(sess.id)
        await s.refresh(sess)
        return sess, d


async def _make_venue(Session, made):
    async with Session() as s:
        venue = Venue(id=uuid.uuid4(), name=f"Conc venue custom {uuid.uuid4().hex[:6]}")
        s.add(venue)
        await s.commit()
        made["venue_ids"].append(venue.id)
        await s.refresh(venue)
        return venue


def _matching_date(slot):
    today = service.club_today()
    return next(d for d in service.trial_window(today) if d.weekday() == slot.weekday)


async def _outcome(coro):
    """status, payload — AppException args or the returned Athlete's status."""
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


# ── 1. Two schedule calls racing for the last seat ───────────────────────────

@pytest.mark.asyncio
async def test_two_concurrent_schedules_for_the_last_seat_exactly_one_wins(pg_setup, widen_the_race_window):
    Session, made = pg_setup
    prog, slot, venue = await _make_program(Session, made)
    d = _matching_date(slot)
    coach = await _make_coach(Session, made)
    a1 = await _make_registrant(Session, made, prog.id)
    a2 = await _make_registrant(Session, made, prog.id)

    async with Session() as cap_session:
        await service.set_trial_capacity(
            cap_session, CapacityIn(program_slot_id=slot.id, date=d, capacity=1)
        )

    async def _schedule(athlete_id):
        async with Session() as s:
            return await service.schedule_trial(
                s, athlete_id, ScheduleIn(program_slot_id=slot.id, date=d, coach_id=coach.id, contacted=False)
            )

    results = await asyncio.gather(_outcome(_schedule(a1.id)), _outcome(_schedule(a2.id)))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    failed = next(r for r in results if r[0] == "error")
    assert failed[1] == "TRIAL_SLOT_FULL"

    async with Session() as s:
        sess = (await s.execute(
            select(TrialSession).where(TrialSession.program_slot_id == slot.id, TrialSession.date == d)
        )).scalar_one()
        booked = (await s.execute(
            select(Athlete).where(Athlete.trial_session_id == sess.id, Athlete.status == "trial")
        )).scalars().all()
        assert len(booked) == 1, "overbooked: two athletes hold the single seat"
        assert sess.capacity == 1


# ── 2. Capacity lowered concurrently with a schedule: never booked > capacity

@pytest.mark.asyncio
async def test_concurrent_schedule_and_capacity_drop_never_overbooks(pg_setup, widen_the_race_window):
    Session, made = pg_setup
    prog, slot, venue = await _make_program(Session, made, weekday=5)
    d = _matching_date(slot)
    coach = await _make_coach(Session, made)
    a_existing = await _make_registrant(Session, made, prog.id)
    a_new = await _make_registrant(Session, made, prog.id)

    async with Session() as s0:
        await service.set_trial_capacity(s0, CapacityIn(program_slot_id=slot.id, date=d, capacity=2))
        await service.schedule_trial(
            s0, a_existing.id, ScheduleIn(program_slot_id=slot.id, date=d, coach_id=coach.id, contacted=False)
        )

    async def _schedule_second():
        async with Session() as s:
            return await service.schedule_trial(
                s, a_new.id, ScheduleIn(program_slot_id=slot.id, date=d, coach_id=coach.id, contacted=False)
            )

    async def _lower_capacity():
        async with Session() as s:
            return await service.set_trial_capacity(s, CapacityIn(program_slot_id=slot.id, date=d, capacity=1))

    results = await asyncio.gather(_outcome(_schedule_second()), _outcome(_lower_capacity()))
    statuses = [r[0] for r in results]
    # Whichever ran first under the lock wins; the other necessarily refuses,
    # since capacity 2/booked 1 cannot both admit a second child AND drop to 1.
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] in ("TRIAL_SLOT_FULL", "TRIAL_CAPACITY_BELOW_BOOKED")

    async with Session() as s:
        sess = (await s.execute(
            select(TrialSession).where(TrialSession.program_slot_id == slot.id, TrialSession.date == d)
        )).scalar_one()
        booked = len((await s.execute(
            select(Athlete).where(Athlete.trial_session_id == sess.id, Athlete.status == "trial")
        )).scalars().all())
        assert booked <= sess.capacity, f"booked={booked} capacity={sess.capacity}"


# ── 4. Two concurrent 'tidak hadir' calls on the same athlete ───────────────

@pytest.mark.asyncio
async def test_two_concurrent_not_attended_calls_count_one_absence_not_two(pg_setup):
    Session, made = pg_setup
    prog, slot, venue = await _make_program(Session, made, weekday=4)
    d = _matching_date(slot)
    coach = await _make_coach(Session, made)
    a = await _make_registrant(Session, made, prog.id)

    async with Session() as s0:
        await service.schedule_trial(
            s0, a.id, ScheduleIn(program_slot_id=slot.id, date=d, coach_id=coach.id, contacted=False)
        )
        # Move the session into the past so attendance can be recorded (as if
        # time had passed) without waiting 28+ days for a real test run.
        sess = (await s0.execute(
            select(TrialSession).where(TrialSession.program_slot_id == slot.id, TrialSession.date == d)
        )).scalar_one()
        sess.date = service.club_today()
        await s0.commit()

    async def _not_attended():
        async with Session() as s:
            return await service.record_attendance(s, a.id, AttendanceIn(attended=False))

    results = await asyncio.gather(_outcome(_not_attended()), _outcome(_not_attended()))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "REGISTRATION_REVIEW_WRONG_STAGE"

    async with Session() as s:
        refreshed = await s.get(Athlete, a.id)
        assert refreshed.trial_absences == 1, "double click counted the absence twice"
        assert refreshed.status == "pending" and refreshed.trial_session_id is None


# ── 5. Two schedule calls racing for the last seat of a slot khusus ─────────

@pytest.mark.asyncio
async def test_two_concurrent_schedules_for_the_last_seat_of_a_custom_slot(pg_setup, widen_the_race_window):
    """Same race as test 1, but for an admin-made slot khusus, not a program slot
    (pendaftaran-slot-khusus.md): the lock must hold there too."""
    Session, made = pg_setup
    prog, _slot, _venue = await _make_program(Session, made)
    sess, _d = await _make_custom_session(Session, made, capacity=1)
    coach = await _make_coach(Session, made)
    a1 = await _make_registrant(Session, made, prog.id)
    a2 = await _make_registrant(Session, made, prog.id)  # a different program: slot khusus takes any

    async def _schedule(athlete_id):
        async with Session() as s:
            return await service.schedule_trial(
                s, athlete_id, ScheduleIn(trial_session_id=sess.id, coach_id=coach.id, contacted=False)
            )

    results = await asyncio.gather(_outcome(_schedule(a1.id)), _outcome(_schedule(a2.id)))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    failed = next(r for r in results if r[0] == "error")
    assert failed[1] == "TRIAL_SLOT_FULL"

    async with Session() as s:
        booked = (await s.execute(
            select(Athlete).where(Athlete.trial_session_id == sess.id, Athlete.status == "trial")
        )).scalars().all()
        assert len(booked) == 1, "overbooked: two athletes hold the single slot khusus seat"


# ── 6. Two admins creating the same slot khusus at once ─────────────────────

@pytest.mark.asyncio
async def test_two_concurrent_creates_of_the_same_custom_slot_exactly_one_wins(
    pg_setup, widen_the_duplicate_slot_race_window
):
    """uq_trial_sessions_custom_slot (migration a3b4c5d6e7f8): the app-level
    duplicate pre-check alone has a race window, so the database must refuse
    the second identical slot khusus itself."""
    Session, made = pg_setup
    venue = await _make_venue(Session, made)
    tomorrow = service.club_today() + timedelta(days=1)
    body = TrialSessionCreate(date=tomorrow, start=time(9, 0), end=time(10, 0), venue_id=venue.id, capacity=6)

    async def _create():
        async with Session() as s:
            return await service.create_trial_session(s, body, created_by=None)

    results = await asyncio.gather(_outcome(_create()), _outcome(_create()))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    failed = next(r for r in results if r[0] == "error")
    assert failed[1] == "TRIAL_SESSION_EXISTS"

    async with Session() as s:
        rows = (await s.execute(
            select(TrialSession).where(
                TrialSession.program_slot_id.is_(None), TrialSession.date == tomorrow, TrialSession.venue_id == venue.id
            )
        )).scalars().all()
        assert len(rows) == 1, "two identical slot khusus rows were created"
        made["custom_session_ids"].append(rows[0].id)
