"""Postgres-only concurrency test: two parallel week requests must
produce exactly one session per (program_slot, date) (kontrak sesi-latihan.md
§Tests). Same reasoning as tests/test_members_concurrency.py: SQLite has
no real second connection.

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tsl_conc \\
        uv run pytest tests/test_sessions_concurrency.py -q -s
"""
import asyncio
import os
import uuid
from datetime import date, time, timedelta

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.sessions import service
from app.models.session import TrainingSession
from app.models.training import ClassLevel, Program, ProgramSlot, TrainingTier

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db"
)


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"tier_ids": [], "level_ids": [], "program_ids": [], "slot_ids": []}

    yield Session, made

    async with Session() as s:
        await s.execute(delete(TrainingSession).where(TrainingSession.program_slot_id.in_(made["slot_ids"])))
        await s.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(made["slot_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(ClassLevel).where(ClassLevel.id.in_(made["level_ids"])))
        await s.execute(delete(TrainingTier).where(TrainingTier.id.in_(made["tier_ids"])))
        await s.commit()
    await engine.dispose()


async def _setup_slot(Session, made):
    async with Session() as s:
        tier = TrainingTier(id=uuid.uuid4(), name=f"SLConc tier {uuid.uuid4().hex[:6]}", order_index=0)
        level = ClassLevel(id=uuid.uuid4(), name=f"SLConc level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        program = Program(id=uuid.uuid4(), name=f"SLConc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
        s.add_all([tier, level, program])
        await s.flush()
        slot = ProgramSlot(
            id=uuid.uuid4(), program_id=program.id, weekday=5, start_time=time(10, 0), end_time=time(12, 0),
            class_level_id=level.id,
        )
        s.add(slot)
        await s.commit()
        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["program_ids"].append(program.id)
        made["slot_ids"].append(slot.id)
        return slot.id


def _next_saturday() -> date:
    base = date.today() + timedelta(days=21)
    return base + timedelta(days=(5 - base.weekday()) % 7)


@pytest.mark.asyncio
async def test_two_parallel_week_requests_generate_one_session_per_slot_date(pg_setup):
    Session, made = pg_setup
    await _setup_slot(Session, made)
    monday = _next_saturday() - timedelta(days=5)

    async def _ensure():
        async with Session() as s:
            await service.ensure_week(s, monday)

    await asyncio.gather(_ensure(), _ensure())

    async with Session() as s:
        count = (
            await s.execute(
                select(func.count()).select_from(TrainingSession).where(
                    TrainingSession.program_slot_id.in_(made["slot_ids"])
                )
            )
        ).scalar_one()
        assert count == 1, f"expected exactly one generated session, got {count}"
