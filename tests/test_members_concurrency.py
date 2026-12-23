"""Postgres-only concurrency test for Anggota moves (kontrak kelas-anggota.md).

Same reasoning as tests/test_family_races_concurrency.py: SQLite has no real
second connection, so this race needs two actual connections on an actual
row lock. Skipped unless PG_CONCURRENCY_URL is set, pointed at a MIGRATED
throwaway database (never `t`, never allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tka_conc \\
        uv run pytest tests/test_members_concurrency.py -q -s

Decision (contract asks to pick one): the athlete row lock (FOR UPDATE) means
two concurrent moves serialize rather than interleave — both apply cleanly,
one after the other, each against the state the first one committed. That
gives 2 events, chained (the second's from_value is the first's to_value),
and a final state equal to whichever write committed last — never a lost
update and never two rows disagreeing about who "won".
"""
import asyncio
import os
import uuid
from datetime import date
from unittest.mock import patch

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.members import service
from app.models.registration import Athlete, AthleteMemberEvent, RegistrantProfile
from app.models.training import ClassLevel, Program, TrainingTier
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db"
)


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "tier_ids": [], "level_ids": [], "program_ids": [], "athlete_ids": []}

    yield Session, made

    async with Session() as s:
        athlete_ids = made["athlete_ids"]
        await s.execute(delete(AthleteMemberEvent).where(AthleteMemberEvent.athlete_id.in_(athlete_ids)))
        await s.execute(delete(Athlete).where(Athlete.id.in_(athlete_ids)))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(ClassLevel).where(ClassLevel.id.in_(made["level_ids"])))
        await s.execute(delete(TrainingTier).where(TrainingTier.id.in_(made["tier_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _setup_member(Session, made):
    async with Session() as s:
        tier = TrainingTier(id=uuid.uuid4(), name=f"MembConc tier {uuid.uuid4().hex[:6]}", order_index=0)
        s.add(tier)
        await s.flush()
        level_a = ClassLevel(id=uuid.uuid4(), name=f"MembConc A {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        level_b = ClassLevel(id=uuid.uuid4(), name=f"MembConc B {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=1)
        level_start = ClassLevel(id=uuid.uuid4(), name=f"MembConc S {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=2)
        prog = Program(id=uuid.uuid4(), name=f"MembConc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
        s.add_all([level_a, level_b, level_start, prog])
        await s.flush()
        parent = User(
            id=uuid.uuid4(), name="Ortu Konkuren", email=f"membconc-{uuid.uuid4().hex[:10]}@example.com",
            status="active", is_verified=True, password_hash=None,
        )
        s.add(parent)
        await s.flush()
        s.add(RegistrantProfile(user_id=parent.id, kind="parent", phone="0812", relation="Ayah"))
        athlete = Athlete(
            id=uuid.uuid4(), account_id=parent.id, is_self=False, name=f"Anak Konkuren {uuid.uuid4().hex[:6]}",
            birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
            program_id=prog.id, status="active", level_id=level_start.id,
        )
        s.add(athlete)
        await s.commit()
        made["tier_ids"].append(tier.id)
        made["level_ids"] += [level_a.id, level_b.id, level_start.id]
        made["program_ids"].append(prog.id)
        made["user_ids"].append(parent.id)
        made["athlete_ids"].append(athlete.id)
        return athlete.id, level_a.id, level_b.id, level_start.id


@pytest.fixture
def widen_the_capacity_race_window():
    """Force a move() to sleep right after it counts the target level's
    members (before it commits), so a concurrent second move() really does
    read the same "capacity not reached yet" state instead of the race
    window closing before it gets there on a fast local Postgres.
    """
    orig = service._member_count

    async def _slow(db, level_id, exclude_athlete_id):
        out = await orig(db, level_id, exclude_athlete_id)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_member_count", new=_slow):
        yield


async def _setup_two_members_one_seat(Session, made, capacity: int = 1):
    """Two distinct athletes, both eligible to move into a level with a
    single free seat (reviewer-requested race: different athletes, not the
    same one twice)."""
    async with Session() as s:
        tier = TrainingTier(id=uuid.uuid4(), name=f"MembConc tier {uuid.uuid4().hex[:6]}", order_index=0)
        s.add(tier)
        await s.flush()
        target = ClassLevel(
            id=uuid.uuid4(), name=f"MembConc Target {uuid.uuid4().hex[:6]}", tier_id=tier.id,
            order_index=0, capacity=capacity,
        )
        start_a = ClassLevel(id=uuid.uuid4(), name=f"MembConc SA {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=1)
        start_b = ClassLevel(id=uuid.uuid4(), name=f"MembConc SB {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=2)
        prog = Program(id=uuid.uuid4(), name=f"MembConc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
        s.add_all([target, start_a, start_b, prog])
        await s.flush()

        athlete_ids = []
        for start_level, label in ((start_a, "A"), (start_b, "B")):
            parent = User(
                id=uuid.uuid4(), name=f"Ortu Konkuren {label}", email=f"membconc-{uuid.uuid4().hex[:10]}@example.com",
                status="active", is_verified=True, password_hash=None,
            )
            s.add(parent)
            await s.flush()
            s.add(RegistrantProfile(user_id=parent.id, kind="parent", phone="0812", relation="Ayah"))
            athlete = Athlete(
                id=uuid.uuid4(), account_id=parent.id, is_self=False,
                name=f"Anak Konkuren {label} {uuid.uuid4().hex[:6]}",
                birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
                program_id=prog.id, status="active", level_id=start_level.id,
            )
            s.add(athlete)
            made["user_ids"].append(parent.id)
            athlete_ids.append(athlete.id)
        await s.commit()
        made["tier_ids"].append(tier.id)
        made["level_ids"] += [target.id, start_a.id, start_b.id]
        made["program_ids"].append(prog.id)
        made["athlete_ids"] += athlete_ids
        return athlete_ids[0], athlete_ids[1], target.id


@pytest.mark.asyncio
async def test_two_different_athletes_into_one_seat_only_one_wins(pg_setup, widen_the_capacity_race_window):
    """Reviewer fix 1: the target level row must be locked, not just the
    athlete — otherwise both concurrent moves read "1 free seat" and both
    commit, leaving the level over capacity."""
    Session, made = pg_setup
    athlete_a, athlete_b, target_level = await _setup_two_members_one_seat(Session, made, capacity=1)

    from types import SimpleNamespace

    async def _move(athlete_id):
        async with Session() as s:
            body = SimpleNamespace(
                model_fields_set={"level_id", "reason"}, level_id=target_level, program_id=None,
                coach_profile_id=None, reason="pindah level konkuren",
            )
            return await service.move(s, athlete_id, body, None)

    results = await asyncio.gather(_move(athlete_a), _move(athlete_b), return_exceptions=True)

    from app.core.exceptions import AppException

    successes = [r for r in results if not isinstance(r, Exception)]
    failures = [r for r in results if isinstance(r, Exception)]
    assert len(successes) == 1, f"expected exactly one winner, got {len(successes)} successes: {results}"
    assert len(failures) == 1
    assert isinstance(failures[0], AppException) and failures[0].code == "LEVEL_FULL", failures[0]

    async with Session() as s:
        count = (
            await s.execute(
                select(func.count()).where(Athlete.status == "active", Athlete.level_id == target_level)
            )
        ).scalar_one()
        assert count == 1, f"level ended up with {count} members, capacity is 1"


@pytest.mark.asyncio
async def test_two_concurrent_level_moves_serialize_to_a_consistent_state(pg_setup):
    Session, made = pg_setup
    athlete_id, level_a, level_b, level_start = await _setup_member(Session, made)

    from types import SimpleNamespace

    async def _move(level_id):
        async with Session() as s:
            body = SimpleNamespace(
                model_fields_set={"level_id", "reason"}, level_id=level_id, program_id=None,
                coach_profile_id=None, reason="hasil asesmen ulang konkuren",
            )
            return await service.move(s, athlete_id, body, None)

    results = await asyncio.gather(_move(level_a), _move(level_b), return_exceptions=True)
    assert not any(isinstance(r, Exception) for r in results), results

    async with Session() as s:
        athlete = await s.get(Athlete, athlete_id)
        assert athlete.level_id in (level_a, level_b)

        events = (
            await s.execute(
                select(AthleteMemberEvent)
                .where(AthleteMemberEvent.athlete_id == athlete_id, AthleteMemberEvent.kind == "level")
                .order_by(AthleteMemberEvent.at)
            )
        ).scalars().all()
        assert len(events) == 2, f"expected exactly 2 level events (serialized), got {len(events)}"
        # Chained: the second move's "from" is the first move's "to" — no lost update.
        assert events[1].from_value == events[0].to_value
        assert str(athlete.level_id) == events[1].to_value
