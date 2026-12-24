"""Postgres-only test: program schedule upsert-in-place under a real
ondelete=RESTRICT FK (kontrak kelola-pelatihan-v7.md §0). SQLite's PRAGMA
foreign_keys enforcement covers the same assertions (tests/test_training_
schedule.py), but the contract explicitly asks for PG coverage too.

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tkp_kp \\
        uv run pytest tests/test_training_schedule_pg.py -q -s
"""
import asyncio
import os
import uuid
from datetime import date, time, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.sessions import service as sessions_service
from app.api.v1.training import service as training_service
from app.models.session import SessionAttendance, TrainingSession, TrainingSessionCoach
from app.models.training import ClassLevel, Program, ProgramSlot, TrainingTier, Venue
from app.schemas.training import ClassLevelUpdate, ProgramCreate, ProgramUpdate, ScheduleIn

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="set PG_CONCURRENCY_URL to run this against a throwaway db"
)


@pytest.fixture
async def pg():
    engine = create_async_engine(PG_URL, pool_size=5, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"tier_ids": [], "level_ids": [], "program_ids": [], "slot_ids": [], "venue_ids": []}

    yield Session, made

    async with Session() as s:
        session_ids = [
            row.id for row in (
                await s.execute(select(TrainingSession).where(TrainingSession.program_slot_id.in_(made["slot_ids"])))
            ).scalars()
        ]
        await s.execute(delete(SessionAttendance).where(SessionAttendance.session_id.in_(session_ids)))
        await s.execute(delete(TrainingSessionCoach).where(TrainingSessionCoach.session_id.in_(session_ids)))
        await s.execute(delete(TrainingSession).where(TrainingSession.id.in_(session_ids)))
        await s.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(made["slot_ids"])))
        for prog in (await s.execute(select(Program).where(Program.id.in_(made["program_ids"])))).scalars():
            prog.levels = []
            await s.delete(prog)
        await s.flush()
        await s.execute(delete(ClassLevel).where(ClassLevel.id.in_(made["level_ids"])))
        await s.execute(delete(TrainingTier).where(TrainingTier.id.in_(made["tier_ids"])))
        await s.execute(delete(Venue).where(Venue.id.in_(made["venue_ids"])))
        await s.commit()
    await engine.dispose()


def _next_weekday(wd: int) -> date:
    base = date.today() + timedelta(days=21)
    return base + timedelta(days=(wd - base.weekday()) % 7)


@pytest.mark.asyncio
async def test_removing_a_day_deactivates_the_slot_under_a_real_restrict_fk(pg):
    """The actual regression this feature fixes: against real Postgres, a
    blind `row.slots = []` on a slot that already generated a session would
    raise IntegrityError on the RESTRICT FK. The safe path must not."""
    Session, made = pg
    async with Session() as s:
        tier = TrainingTier(id=uuid.uuid4(), name=f"KPV7pg tier {uuid.uuid4().hex[:6]}", order_index=0)
        s.add(tier)
        await s.flush()
        venue = Venue(id=uuid.uuid4(), name=f"KPV7pg venue {uuid.uuid4().hex[:6]}", order_index=0)
        level = ClassLevel(id=uuid.uuid4(), name=f"KPV7pg level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        s.add_all([level, venue])
        await s.flush()
        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["venue_ids"].append(venue.id)

        weekday = 5
        row = await training_service.create_program(
            s, ProgramCreate(
                name=f"KPV7pg program {uuid.uuid4().hex[:6]}", level_ids=[level.id],
                schedule=ScheduleIn(days=[weekday], start_time=time(10), end_time=time(12), venue_id=venue.id),
            ),
        )
        await s.commit()
        made["program_ids"].append(row.id)
        made["slot_ids"].append(row.slots[0].id)

        monday = _next_weekday(weekday) - timedelta(days=weekday)
        await sessions_service.ensure_week(s, monday)
        await s.commit()

        slot_id = row.slots[0].id
        sessions_before = (
            await s.execute(select(TrainingSession).where(TrainingSession.program_slot_id == slot_id))
        ).scalars().all()
        assert len(sessions_before) == 1

        await training_service.update_program(
            s, row.id, ProgramUpdate(schedule=ScheduleIn(days=[], start_time=None, end_time=None))
        )
        await s.commit()  # a blind replace would IntegrityError right here

        slot = await s.get(ProgramSlot, slot_id, populate_existing=True)
        assert slot is not None and slot.is_active is False
        # The session itself was still terjadwal/unopened: it is cancelled
        # (not kept) per kontrak §0 — only opened/sent/diliburkan sessions
        # are untouched; the surviving history is the deactivated SLOT row.
        sessions_after = (
            await s.execute(select(TrainingSession).where(TrainingSession.program_slot_id == slot_id))
        ).scalars().all()
        assert len(sessions_after) == 0


@pytest.mark.asyncio
async def test_level_removed_from_program_deactivates_its_slot_under_pg(pg):
    Session, made = pg
    async with Session() as s:
        tier = TrainingTier(id=uuid.uuid4(), name=f"KPV7pg tier {uuid.uuid4().hex[:6]}", order_index=0)
        s.add(tier)
        await s.flush()
        venue = Venue(id=uuid.uuid4(), name=f"KPV7pg venue {uuid.uuid4().hex[:6]}", order_index=0)
        level = ClassLevel(id=uuid.uuid4(), name=f"KPV7pg level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        s.add_all([level, venue])
        await s.flush()
        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["venue_ids"].append(venue.id)

        weekday = 1
        row = await training_service.create_program(
            s, ProgramCreate(
                name=f"KPV7pg program {uuid.uuid4().hex[:6]}", level_ids=[level.id],
                schedule=ScheduleIn(days=[weekday], start_time=time(10), end_time=time(12), venue_id=venue.id),
            ),
        )
        await s.commit()
        made["program_ids"].append(row.id)
        made["slot_ids"].append(row.slots[0].id)

        monday = _next_weekday(weekday) - timedelta(days=weekday)
        await sessions_service.ensure_week(s, monday)
        await s.commit()

        await training_service.update_program(
            s, row.id,
            ProgramUpdate(level_ids=[], schedule=ScheduleIn(days=[weekday], start_time=time(10), end_time=time(12), venue_id=venue.id)),
        )
        await s.commit()  # would IntegrityError under a blind replace

        slots = (await s.execute(select(ProgramSlot).where(ProgramSlot.program_id == row.id))).scalars().all()
        assert len(slots) == 1
        assert slots[0].is_active is False


@pytest.mark.asyncio
async def test_level_leaving_a_program_from_the_level_side_deactivates_its_slot_under_pg(pg):
    Session, made = pg
    async with Session() as s:
        tier = TrainingTier(id=uuid.uuid4(), name=f"KPV7pg tier {uuid.uuid4().hex[:6]}", order_index=0)
        s.add(tier)
        await s.flush()
        venue = Venue(id=uuid.uuid4(), name=f"KPV7pg venue {uuid.uuid4().hex[:6]}", order_index=0)
        level = ClassLevel(id=uuid.uuid4(), name=f"KPV7pg level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        s.add_all([level, venue])
        await s.flush()
        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["venue_ids"].append(venue.id)

        weekday = 2
        row = await training_service.create_program(
            s, ProgramCreate(
                name=f"KPV7pg program {uuid.uuid4().hex[:6]}", level_ids=[level.id],
                schedule=ScheduleIn(days=[weekday], start_time=time(10), end_time=time(12), venue_id=venue.id),
            ),
        )
        await s.commit()
        made["program_ids"].append(row.id)
        made["slot_ids"].append(row.slots[0].id)

        monday = _next_weekday(weekday) - timedelta(days=weekday)
        await sessions_service.ensure_week(s, monday)
        await s.commit()

        await training_service.update_level(s, level.id, ClassLevelUpdate(program_ids=[]))
        await s.commit()  # would IntegrityError under a blind replace

        slots = (await s.execute(select(ProgramSlot).where(ProgramSlot.program_id == row.id))).scalars().all()
        assert len(slots) == 1
        assert slots[0].is_active is False
        program_row = await s.get(Program, row.id, populate_existing=True)
        assert level.id not in {lv.id for lv in program_row.levels}


# ── M2 (review): program edit vs ensure_week, concurrently ─────────────────


@pytest.mark.asyncio
async def test_m2_concurrent_deactivate_vs_ensure_week_leaves_no_orphan_session(pg):
    """The exact race review M2 flags: one request deactivates a slot's
    schedule while another, concurrently, generates that same week's
    sessions. Whichever interleaving actually happens, there must never be
    a `terjadwal` session left sitting on an inactive slot afterwards —
    `_apply_slots_safely`'s cleanup catches the case where ensure_week ran
    first, and ensure_week's locked fresh recheck catches the case where
    the edit is concurrent or wins the race.
    """
    Session, made = pg
    async with Session() as setup:
        tier = TrainingTier(id=uuid.uuid4(), name=f"KPV7pg tier {uuid.uuid4().hex[:6]}", order_index=0)
        setup.add(tier)
        await setup.flush()
        venue = Venue(id=uuid.uuid4(), name=f"KPV7pg venue {uuid.uuid4().hex[:6]}", order_index=0)
        level = ClassLevel(id=uuid.uuid4(), name=f"KPV7pg level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        setup.add_all([level, venue])
        await setup.flush()
        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["venue_ids"].append(venue.id)

        weekday = 4
        program = await training_service.create_program(
            setup, ProgramCreate(
                name=f"KPV7pg race {uuid.uuid4().hex[:6]}", level_ids=[level.id],
                schedule=ScheduleIn(days=[weekday], start_time=time(10), end_time=time(12), venue_id=venue.id),
            ),
        )
        await setup.commit()
        program_id, slot_id = program.id, program.slots[0].id
        made["program_ids"].append(program_id)
        made["slot_ids"].append(slot_id)

    monday = _next_weekday(weekday) - timedelta(days=weekday)

    for _ in range(10):
        # Make sure there is something active to race over this round.
        async with Session() as reset:
            await training_service.update_program(
                reset, program_id,
                ProgramUpdate(schedule=ScheduleIn(days=[weekday], start_time=time(10), end_time=time(12), venue_id=venue.id)),
            )
            await reset.commit()

        async def _deactivate():
            async with Session() as s:
                await training_service.update_program(
                    s, program_id, ProgramUpdate(schedule=ScheduleIn(days=[], start_time=None, end_time=None))
                )
                await s.commit()

        async def _generate():
            async with Session() as s:
                await sessions_service.ensure_week(s, monday)

        await asyncio.gather(_deactivate(), _generate())

        async with Session() as check:
            orphans = (
                await check.execute(
                    select(TrainingSession).where(
                        TrainingSession.program_slot_id == slot_id, TrainingSession.date >= monday,
                        TrainingSession.date <= monday + timedelta(days=6), TrainingSession.status == "terjadwal",
                    )
                )
            ).scalars().all()
            assert orphans == [], "a terjadwal session survived on a deactivated slot"
