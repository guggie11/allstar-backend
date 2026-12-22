"""Postgres-only concurrency tests for Tahap B (asesmen, keputusan).

Same pattern as test_registration_concurrency.py: skipped unless
PG_CONCURRENCY_URL is set, points at a MIGRATED throwaway database (tb_<x>
on tr-pg), teardown deletes exactly what this file made.

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tb_tahapb \\
        uv run pytest tests/test_registration_tahap_b_concurrency.py -q -s
"""
import asyncio
import os
import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.registration import service
from app.core.curriculum_seed import seed_curriculum_categories
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.core.training_seed import seed_training
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumCategory, CurriculumMaterial
from app.models.registration import (
    Athlete,
    RegistrantProfile,
    RegistrationAssessment,
)
from app.models.training import ClassLevel, Program, TrainingTier
from app.models.user import User
from app.schemas.registration import AssessmentIn, DecisionIn, ScoreIn

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against tr-pg")


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "athlete_ids": []}

    async with Session() as s:
        await seed_training(s)
        await seed_curriculum_categories(s)

    yield Session, made

    async with Session() as s:
        await s.execute(delete(Athlete).where(Athlete.id.in_(made["athlete_ids"])))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(CoachProfile).where(CoachProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _materials(Session):
    async with Session() as s:
        prog = (await s.execute(select(ClassLevel.tier_id).limit(1))).first()  # ensure seed landed
        assert prog is not None
        cats = (await s.execute(select(CurriculumCategory))).scalars().all()
        by_code = {c.code: c for c in cats}
        teknik_sub = next(c for c in cats if c.parent_id == by_code["teknik"].id)
        tiers = {t.name: t for t in (await s.execute(select(TrainingTier))).scalars().all()}
        m = CurriculumMaterial(
            id=uuid.uuid4(), subcategory_id=teknik_sub.id, tier_id=tiers["Pemula"].id,
            name=f"Conc TB {uuid.uuid4().hex[:8]}",
        )
        s.add(m)
        await s.commit()
        await s.refresh(m)
        return m


async def _make_athlete_at_asesmen(Session, made, program_id, coach_id=None):
    async with Session() as s:
        user = User(
            id=uuid.uuid4(), name="Orang Tua Konkuren TB", email=f"conctb-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(user)
        await s.flush()
        s.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
        athlete = Athlete(
            id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Anak Konkuren TB {uuid.uuid4().hex[:6]}",
            birth_date=service.club_today().replace(year=service.club_today().year - 10), sex="L",
            experience="none", gear="advice", program_id=program_id, status="trial",
            reg_no=f"REG-CONCTB-{uuid.uuid4().hex[:6]}", submitted_at=service._now(), media_consent=False,
            trial_attended=True, trial_coach_id=coach_id,
        )
        s.add(athlete)
        await s.commit()
        made["user_ids"].append(user.id)
        made["athlete_ids"].append(athlete.id)
        await s.refresh(athlete)
        return athlete


async def _make_coach(Session, made):
    async with Session() as s:
        user = User(
            id=uuid.uuid4(), name="Coach Konkuren TB", email=f"conctb-coach-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(user)
        await s.flush()
        coach = CoachProfile(id=uuid.uuid4(), user_id=user.id, position="coach", status="active")
        s.add(coach)
        await s.commit()
        made["user_ids"].append(user.id)
        await s.refresh(coach)
        return coach


async def _a_program(Session):
    async with Session() as s:
        prog = (await s.execute(select(Program).where(Program.is_active.is_(True)).limit(1))).scalar_one()
        return prog


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


@pytest.mark.asyncio
async def test_two_concurrent_first_assessments_result_in_one_row(pg_setup):
    Session, made = pg_setup
    coach = await _make_coach(Session, made)
    prog = await _a_program(Session)
    athlete = await _make_athlete_at_asesmen(Session, made, prog.id, coach.id)
    material = await _materials(Session)
    body = AssessmentIn(scores=[ScoreIn(material_id=material.id, score=3)], gear_safe=True, note="Catatan konkuren")

    async def _save():
        async with Session() as s:
            return await service.upsert_assessment(s, athlete.id, body, None)

    results = await asyncio.gather(_outcome(_save()), _outcome(_save()))
    assert [r[0] for r in results] == ["ok", "ok"], results  # both upsert successfully (lock serializes them)

    async with Session() as s:
        rows = (await s.execute(select(RegistrationAssessment).where(RegistrationAssessment.athlete_id == athlete.id))).scalars().all()
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_two_concurrent_decisions_exactly_one_succeeds(pg_setup):
    Session, made = pg_setup
    coach = await _make_coach(Session, made)
    prog = await _a_program(Session)
    athlete = await _make_athlete_at_asesmen(Session, made, prog.id, coach.id)
    material = await _materials(Session)

    async with Session() as s:
        await service.upsert_assessment(
            s, athlete.id,
            AssessmentIn(scores=[ScoreIn(material_id=material.id, score=3)], gear_safe=True, note="Catatan"),
            None,
        )
        level = (await s.execute(select(ClassLevel).where(ClassLevel.is_active.is_(True)).limit(1))).scalar_one()

    body = DecisionIn(decision="terima", level_id=level.id)

    async def _decide():
        async with Session() as s:
            return await service.save_decision(s, athlete.id, body, None)

    results = await asyncio.gather(_outcome(_decide()), _outcome(_decide()))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    failed = next(r for r in results if r[0] == "error")
    assert failed[1] == "ALREADY_DECIDED"
