"""Postgres-only concurrency test: delete vs. public-order reorder (#36 MEDIUM).

Same reasoning as tests/test_family_races_concurrency.py: SQLite has no real
second connection, so this race needs two actual connections on actual row
locks. Skipped unless PG_CONCURRENCY_URL is set, pointed at a MIGRATED
throwaway database (never `t`, never allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/td_x \\
        uv run pytest tests/test_coaches_public_order_concurrency.py -q -s

Every row this file creates is deleted again at teardown, by exact id.

delete_user's coach-hiding renumber and training/coaches.set_public_order
both touch the public coach_profiles set. Without a lock, a delete racing a
reorder can read each other's about-to-change public_order values and leave
duplicates or gaps once both commit. Both paths now lock the public set
first (`SELECT ... WHERE is_public FOR UPDATE ORDER BY id`), in the same id
order, before computing and writing — so they serialize instead of racing.
"""
import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.training import coaches
from app.api.v1.users import service as users_service
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.models.coach import CoachProfile
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


@pytest.fixture
def widen_the_delete_lock_window():
    """Hold delete_user's lock on the public set a little longer, so the
    concurrent set_public_order call really has to wait on the row locks
    instead of the two happening to run one after the other by luck.
    """
    orig = users_service.lock_public_coaches

    async def _slow(db):
        rows = await orig(db)
        await asyncio.sleep(0.3)
        return rows

    with patch.object(users_service, "lock_public_coaches", new=_slow):
        yield


@pytest.fixture
async def pg_setup():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "coach_ids": []}

    # Start from no public coaches system-wide, so public_order 1..n is
    # exactly the set this test creates (any stray row from another run
    # would otherwise shift the numbers and make the assertion meaningless).
    async with Session() as s:
        await s.execute(
            CoachProfile.__table__.update().where(CoachProfile.is_public.is_(True)).values(is_public=False, public_order=0)
        )
        await s.commit()

    yield Session, made

    async with Session() as s:
        await s.execute(delete(CoachProfile).where(CoachProfile.id.in_(made["coach_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _make_public_coaches(Session, made, n=5):
    """n coach accounts, all public, numbered 1..n."""
    coaches_out = []
    async with Session() as s:
        for i in range(1, n + 1):
            user = User(
                id=uuid.uuid4(), name=f"Coach Konkuren {i}",
                email=f"coachconc-{uuid.uuid4().hex[:10]}@example.com",
                password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
            )
            s.add(user)
            await s.flush()
            profile = CoachProfile(
                id=uuid.uuid4(), user_id=user.id, position="coach", status="active",
                is_public=True, public_order=i,
            )
            s.add(profile)
            await s.flush()
            made["user_ids"].append(user.id)
            made["coach_ids"].append(profile.id)
            coaches_out.append({"user_id": user.id, "coach_id": profile.id})
        await s.commit()
    return coaches_out


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


def _assert_public_order_is_consistent(rows: list[CoachProfile]):
    public_rows = [r for r in rows if r.is_public]
    orders = sorted(r.public_order for r in public_rows)
    assert orders == list(range(1, len(public_rows) + 1)), (
        f"public_order must be exactly 1..{len(public_rows)} with no gaps or "
        f"duplicates, got {sorted(r.public_order for r in public_rows)}"
    )


async def _clear_public_coaches(Session):
    async with Session() as s:
        await s.execute(
            CoachProfile.__table__.update().where(CoachProfile.is_public.is_(True)).values(is_public=False, public_order=0)
        )
        await s.commit()


@pytest.mark.asyncio
async def test_delete_concurrent_with_reorder_leaves_no_gaps_or_duplicates(
    pg_setup, widen_the_delete_lock_window,
):
    Session, made = pg_setup

    # A handful of iterations: the race can resolve either way (delete first
    # or reorder first), both are fine — what must never happen is a public
    # set left with duplicate or missing order numbers.
    for _ in range(5):
        await _clear_public_coaches(Session)
        coaches_list = await _make_public_coaches(Session, made, n=5)
        target = coaches_list[2]
        all_ids = [c["coach_id"] for c in coaches_list]

        reversed_ids = list(reversed(all_ids))

        async def _delete(user_id=target["user_id"]):
            async with Session() as s:
                return await users_service.delete_user(s, user_id)

        async def _reorder(ids=reversed_ids):
            async with Session() as s:
                return await coaches.set_public_order(s, ids)

        results = await asyncio.gather(_outcome(_delete()), _outcome(_reorder()))
        # Either may fail with a stale-list error if it lost the race against
        # the other's change to the public set, but neither may blow up with
        # anything else (an unhandled exception would surface here instead).
        for status, payload in results:
            if status == "error":
                assert payload in ("VALIDATION_ERROR", "COACH_ACCOUNT_DELETED"), (status, payload)

        async with Session() as s:
            rows = (
                await s.execute(select(CoachProfile).where(CoachProfile.id.in_(all_ids)))
            ).scalars().all()
            _assert_public_order_is_consistent(rows)
