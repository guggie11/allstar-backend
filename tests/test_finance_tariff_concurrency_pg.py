"""Postgres-only concurrency test: at most ONE scheduled tariff version at a
time (kontrak tarif.md §Domain), under two concurrent schedule requests.

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tta_x \\
        uv run pytest tests/test_finance_tariff_concurrency_pg.py -q -s
"""
import asyncio
import os
import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.finance import service as finance_service
from app.api.v1.registration.service import club_today
from app.core.exceptions import AppException
from app.models.finance import FinanceTariffPrice, FinanceTariffVersion
from app.models.training import ClassLevel, Program, ProgramLevel, TrainingTier
from app.schemas.finance import FeesIn, PriceIn, TariffScheduleIn

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="set PG_CONCURRENCY_URL to run this against a throwaway db"
)


@pytest.fixture
async def pg():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=10)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"tier_ids": [], "level_ids": [], "program_ids": []}

    yield Session, made

    async with Session() as s:
        version_ids = [
            row.id for row in (
                await s.execute(
                    select(FinanceTariffVersion.id)
                    .join(FinanceTariffPrice, FinanceTariffPrice.version_id == FinanceTariffVersion.id)
                    .where(FinanceTariffPrice.program_id.in_(made["program_ids"]))
                )
            )
        ]
        await s.execute(delete(FinanceTariffPrice).where(FinanceTariffPrice.version_id.in_(version_ids)))
        await s.execute(delete(FinanceTariffVersion).where(FinanceTariffVersion.id.in_(version_ids)))
        await s.execute(delete(ProgramLevel).where(ProgramLevel.class_level_id.in_(made["level_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(ClassLevel).where(ClassLevel.id.in_(made["level_ids"])))
        await s.execute(delete(TrainingTier).where(TrainingTier.id.in_(made["tier_ids"])))
        await s.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_two_concurrent_schedules_leave_exactly_one_201(pg):
    """The exact race contract §Rules asks for: two POSTs racing to
    schedule a tariff must end with exactly one TERJADWAL version, the
    other refused with the 409 'batalkan jadwal dulu' conflict."""
    Session, made = pg
    async with Session() as setup:
        tier = TrainingTier(id=uuid.uuid4(), name=f"TRFpg tier {uuid.uuid4().hex[:6]}", order_index=0)
        setup.add(tier)
        await setup.flush()
        level = ClassLevel(id=uuid.uuid4(), name=f"TRFpg level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        program = Program(id=uuid.uuid4(), name=f"TRFpg program {uuid.uuid4().hex[:6]}", kind="regular", order_index=0)
        setup.add_all([level, program])
        await setup.flush()
        setup.add(ProgramLevel(program_id=program.id, class_level_id=level.id))
        await setup.commit()
        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["program_ids"].append(program.id)

    today = club_today()
    options = finance_service.effective_options(today, has_version=False)
    today_month = finance_service.month_start(today)
    future_options = [o for o in options if o > today_month]
    month_a, month_b = future_options[0], future_options[-1]

    results = []

    async def _schedule(month, amount):
        async with Session() as s:
            try:
                version = await finance_service.schedule_tariff(
                    s,
                    TariffScheduleIn(
                        effective_month=month,
                        prices=[PriceIn(program_id=program.id, class_level_id=level.id, amount=amount)],
                        fees=FeesIn(), notify_parents=False,
                    ),
                    None,
                )
                results.append(("ok", version.id))
            except AppException as exc:
                results.append(("error", exc.status_code))

    async with Session() as s:
        program = await s.get(Program, made["program_ids"][0])
        level = await s.get(ClassLevel, made["level_ids"][0])

    await asyncio.gather(_schedule(month_a, 111000), _schedule(month_b, 222000))

    oks = [r for r in results if r[0] == "ok"]
    errors = [r for r in results if r[0] == "error"]
    assert len(oks) == 1, f"expected exactly one 201, got {results}"
    assert len(errors) == 1 and errors[0][1] == 409, f"expected the other to 409, got {results}"

    async with Session() as check:
        scheduled = (
            await check.execute(
                select(FinanceTariffVersion).where(
                    FinanceTariffVersion.cancelled_at.is_(None),
                    FinanceTariffVersion.effective_month > today_month,
                )
                .join(FinanceTariffPrice, FinanceTariffPrice.version_id == FinanceTariffVersion.id)
                .where(FinanceTariffPrice.program_id == made["program_ids"][0])
            )
        ).unique().scalars().all()
        assert len(scheduled) == 1, "exactly one scheduled version must survive concurrently"
