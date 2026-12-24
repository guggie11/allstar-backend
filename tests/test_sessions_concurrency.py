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
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.sessions import service
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumCategory, CurriculumMaterial
from app.models.plan import PlanItem, PlanSession, TrainingPlan
from app.models.registration import Athlete
from app.models.session import (
    SessionAttendance,
    SessionScore,
    TrainingSession,
    TrainingSessionCoach,
)
from app.models.training import ClassLevel, ClassLevelCoach, Program, ProgramSlot, TrainingTier
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db"
)


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {
        "tier_ids": [], "level_ids": [], "program_ids": [], "slot_ids": [], "user_ids": [], "athlete_ids": [],
        "material_ids": [], "category_ids": [], "plan_ids": [],
    }

    yield Session, made

    async with Session() as s:
        session_ids = [
            row.id for row in (
                await s.execute(select(TrainingSession).where(TrainingSession.program_slot_id.in_(made["slot_ids"])))
            ).scalars()
        ]
        await s.execute(delete(SessionScore).where(SessionScore.session_id.in_(session_ids)))
        await s.execute(delete(SessionAttendance).where(SessionAttendance.session_id.in_(session_ids)))
        await s.execute(delete(TrainingSessionCoach).where(TrainingSessionCoach.session_id.in_(session_ids)))
        await s.execute(delete(TrainingSession).where(TrainingSession.id.in_(session_ids)))
        await s.execute(delete(PlanItem).where(PlanItem.material_id.in_(made["material_ids"])))
        for plan in (await s.execute(select(TrainingPlan).where(TrainingPlan.id.in_(made["plan_ids"])))).scalars():
            await s.delete(plan)
        await s.flush()
        await s.execute(delete(Athlete).where(Athlete.id.in_(made["athlete_ids"])))
        await s.execute(delete(ClassLevelCoach).where(ClassLevelCoach.class_level_id.in_(made["level_ids"])))
        await s.execute(delete(CoachProfile).where(CoachProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(CurriculumMaterial).where(CurriculumMaterial.id.in_(made["material_ids"])))
        cats = (
            await s.execute(select(CurriculumCategory).where(CurriculumCategory.id.in_(made["category_ids"])))
        ).scalars().all()
        await s.execute(
            delete(CurriculumCategory).where(CurriculumCategory.id.in_([c.id for c in cats if c.parent_id is not None]))
        )
        await s.execute(
            delete(CurriculumCategory).where(CurriculumCategory.id.in_([c.id for c in cats if c.parent_id is None]))
        )
        await s.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(made["slot_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(ClassLevel).where(ClassLevel.id.in_(made["level_ids"])))
        await s.execute(delete(TrainingTier).where(TrainingTier.id.in_(made["tier_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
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


async def _setup_scorable_session(Session, made):
    """A slot + coach + athlete + published plan with one material, and the
    session already generated for the coming Saturday — everything the two
    races below need."""
    async with Session() as s:
        tier = TrainingTier(id=uuid.uuid4(), name=f"SLConc tier {uuid.uuid4().hex[:6]}", order_index=0)
        level = ClassLevel(id=uuid.uuid4(), name=f"SLConc level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        program = Program(
            id=uuid.uuid4(), name=f"SLConc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True,
            levels=[level],
        )
        s.add_all([tier, level, program])
        await s.flush()
        session_date = _next_saturday()
        slot = ProgramSlot(
            id=uuid.uuid4(), program_id=program.id, weekday=5, start_time=time(10, 0), end_time=time(12, 0),
            class_level_id=level.id,
        )
        s.add(slot)
        await s.flush()

        coach_user = User(
            id=uuid.uuid4(), name="Coach Konkuren", email=f"slconc-{uuid.uuid4().hex[:10]}@example.com",
            status="active", is_verified=True, password_hash=None,
        )
        s.add(coach_user)
        await s.flush()
        coach_profile = CoachProfile(id=uuid.uuid4(), user_id=coach_user.id, position="coach", status="active")
        s.add(coach_profile)
        await s.flush()
        s.add(ClassLevelCoach(class_level_id=level.id, coach_profile_id=coach_profile.id, position=1))

        athlete1 = Athlete(
            id=uuid.uuid4(), account_id=coach_user.id, is_self=True, name=f"Atlet Konkuren 1 {uuid.uuid4().hex[:6]}",
            birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
            program_id=program.id, status="active", level_id=level.id,
        )
        athlete2 = Athlete(
            id=uuid.uuid4(), account_id=coach_user.id, is_self=True, name=f"Atlet Konkuren 2 {uuid.uuid4().hex[:6]}",
            birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
            program_id=program.id, status="active", level_id=level.id,
        )
        s.add_all([athlete1, athlete2])

        cat = CurriculumCategory(
            id=uuid.uuid4(), parent_id=None, code=f"slconc-{uuid.uuid4().hex[:6]}", name=f"SLConc kat {uuid.uuid4().hex[:6]}",
        )
        s.add(cat)
        await s.flush()
        sub = CurriculumCategory(
            id=uuid.uuid4(), parent_id=cat.id, code=f"slconc-sub-{uuid.uuid4().hex[:6]}",
            name=f"SLConc subkat {uuid.uuid4().hex[:6]}",
        )
        s.add(sub)
        await s.flush()
        material = CurriculumMaterial(
            id=uuid.uuid4(), subcategory_id=sub.id, tier_id=tier.id, name=f"SLConc materi {uuid.uuid4().hex[:6]}",
        )
        s.add(material)
        await s.flush()

        plan = TrainingPlan(
            id=uuid.uuid4(), class_level_id=level.id, program_id=program.id, month=session_date.replace(day=1),
            status="published",
            sessions=[
                PlanSession(
                    id=uuid.uuid4(), date=session_date, start_time=time(10, 0), end_time=time(12, 0),
                    items=[PlanItem(id=uuid.uuid4(), material_id=material.id, minutes=30, position=0)],
                )
            ],
        )
        s.add(plan)
        await s.commit()

        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["program_ids"].append(program.id)
        made["slot_ids"].append(slot.id)
        made["user_ids"].append(coach_user.id)
        made["athlete_ids"] += [athlete1.id, athlete2.id]
        made["material_ids"].append(material.id)
        made["category_ids"] += [cat.id, sub.id]
        made["plan_ids"].append(plan.id)

        await service.ensure_week(s, session_date - timedelta(days=session_date.weekday()))
        row = (
            await s.execute(
                select(TrainingSession).where(TrainingSession.program_slot_id == slot.id, TrainingSession.date == session_date)
            )
        ).scalar_one()
        # These races are about scoring/send, not the check-in window
        # (tested in tests/test_sessions.py) — open the session right
        # away so a real-world "now" well before the session's actual
        # start doesn't trip SESSION_NOT_OPEN here.
        assigned = await service._assigned_coach_ids(s, row)
        await service._ensure_opened(s, row, assigned)
        await s.commit()
        return row.id, coach_user.id, athlete1.id, athlete2.id, material.id


@pytest.mark.asyncio
async def test_two_coaches_scoring_the_same_cell_concurrently_leave_one_row(pg_setup):
    """Contract §Concurrency: a cell both coaches write at once must not
    error and must not leave two rows — last write wins, under the unique
    constraint, not the pre-check SELECT."""
    Session, made = pg_setup
    session_id, coach_user_id, athlete_id, _athlete2_id, material_id = await _setup_scorable_session(Session, made)

    async with Session() as s:
        await service.checkin(s, session_id, athlete_id, coach_user_id, "hadir")

    async def _score(value: int):
        async with Session() as s:
            await service.upsert_scores(
                s, session_id, athlete_id, coach_user_id, [SimpleNamespace(material_id=material_id, score=value)]
            )

    results = await asyncio.gather(_score(2), _score(4), return_exceptions=True)
    assert not any(isinstance(r, Exception) for r in results), results

    async with Session() as s:
        rows = (
            await s.execute(
                select(SessionScore).where(
                    SessionScore.session_id == session_id, SessionScore.athlete_id == athlete_id,
                    SessionScore.material_id == material_id,
                )
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].score in (2, 4)


@pytest.mark.asyncio
async def test_send_vs_checkin_race_leaves_a_consistent_state(pg_setup):
    """A late check-in racing SEND must not corrupt the report: either SEND
    sees the already-checked-in row (both ready), or SEND's row lock wins
    first and the session ends up sent with a consistent roster either way."""
    Session, made = pg_setup
    session_id, coach_user_id, athlete1_id, athlete2_id, material_id = await _setup_scorable_session(Session, made)

    async with Session() as s:
        await service.checkin(s, session_id, athlete1_id, coach_user_id, "hadir")
        await service.coach_checkin(s, session_id, coach_user_id)
        await service.upsert_scores(
            s, session_id, athlete1_id, coach_user_id, [SimpleNamespace(material_id=material_id, score=3)]
        )

    async def _send():
        async with Session() as s:
            await service.send(s, session_id, coach_user_id)

    async def _checkin_second():
        async with Session() as s:
            await service.checkin(s, session_id, athlete2_id, coach_user_id, "hadir")

    await asyncio.gather(_send(), _checkin_second(), return_exceptions=True)

    async with Session() as s:
        session = await s.get(TrainingSession, session_id)
        assert session.status == "terkirim"
        atts = (
            await s.execute(select(SessionAttendance).where(SessionAttendance.session_id == session_id))
        ).scalars().all()
        # Every roster row ended up in a real status — never half-applied / still "belum".
        assert all(a.status in ("hadir", "telat", "izin", "alpa") for a in atts)
