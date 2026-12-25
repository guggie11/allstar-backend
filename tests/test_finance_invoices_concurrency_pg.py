"""Postgres-only concurrency test: issuing invoices twice at once must never
duplicate a row (kontrak kelola-iuran.md §Issuing: "unique constraint +
ON CONFLICT DO NOTHING ... test it").

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tiu_x \\
        uv run pytest tests/test_finance_invoices_concurrency_pg.py -q -s
"""
import asyncio
import os
import uuid
from datetime import date

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.finance import service as finance_service
from app.models.finance import FinanceInvoice, FinanceTariffPrice, FinanceTariffVersion
from app.models.registration import Athlete
from app.models.training import ClassLevel, Program, ProgramLevel, TrainingTier
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="set PG_CONCURRENCY_URL to run this against a throwaway db"
)

FEB_2027 = date(2027, 2, 1)


@pytest.fixture
async def pg():
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=10)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"tier_ids": [], "level_ids": [], "program_ids": [], "parent_ids": [], "athlete_ids": []}

    yield Session, made

    async with Session() as s:
        await s.execute(delete(FinanceInvoice).where(FinanceInvoice.athlete_id.in_(made["athlete_ids"])))
        await s.execute(delete(Athlete).where(Athlete.id.in_(made["athlete_ids"])))
        version_ids = [
            row for row in (
                await s.execute(
                    select(FinanceTariffPrice.version_id).where(FinanceTariffPrice.program_id.in_(made["program_ids"]))
                )
            ).scalars().all()
        ]
        await s.execute(delete(FinanceTariffPrice).where(FinanceTariffPrice.program_id.in_(made["program_ids"])))
        await s.execute(delete(FinanceTariffVersion).where(FinanceTariffVersion.id.in_(version_ids)))
        await s.execute(delete(ProgramLevel).where(ProgramLevel.class_level_id.in_(made["level_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(ClassLevel).where(ClassLevel.id.in_(made["level_ids"])))
        await s.execute(delete(TrainingTier).where(TrainingTier.id.in_(made["tier_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["parent_ids"])))
        await s.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_two_concurrent_issue_runs_leave_exactly_one_invoice(pg):
    """The exact race contract §Issuing asks for: two concurrent issue runs
    for the same month must leave exactly one invoice per athlete, never
    two (UNIQUE(athlete_id, period_month) + ON CONFLICT DO NOTHING)."""
    Session, made = pg
    async with Session() as setup:
        tier = TrainingTier(id=uuid.uuid4(), name=f"IUpg tier {uuid.uuid4().hex[:6]}", order_index=0)
        setup.add(tier)
        await setup.flush()
        level = ClassLevel(id=uuid.uuid4(), name=f"IUpg level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        program = Program(
            id=uuid.uuid4(), name=f"IUpg program {uuid.uuid4().hex[:6]}", kind="regular", order_index=0,
            billed_monthly=True,
        )
        setup.add_all([level, program])
        await setup.flush()
        setup.add(ProgramLevel(program_id=program.id, class_level_id=level.id))

        version = FinanceTariffVersion(id=uuid.uuid4(), effective_month=FEB_2027, notify_parents=False)
        setup.add(version)
        await setup.flush()
        setup.add(FinanceTariffPrice(version_id=version.id, program_id=program.id, class_level_id=level.id, amount=350000))

        parent = User(
            id=uuid.uuid4(), name="Ortu PG Iuran", email=f"iupgparent-{uuid.uuid4().hex[:8]}@example.com",
            status="active", is_verified=True, password_hash=None,
        )
        setup.add(parent)
        await setup.flush()
        athlete = Athlete(
            id=uuid.uuid4(), account_id=parent.id, is_self=False, name="Anak PG Iuran",
            birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
            program_id=program.id, status="active", level_id=level.id, decided_at=None,
        )
        setup.add(athlete)
        await setup.commit()

        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["program_ids"].append(program.id)
        made["parent_ids"].append(parent.id)
        made["athlete_ids"].append(athlete.id)

    results = []

    async def _issue():
        async with Session() as s:
            try:
                result = await finance_service.issue_invoices(s, FEB_2027)
                results.append(("ok", result.created, result.existing))
            except Exception as exc:  # noqa: BLE001 - captured for assertion
                results.append(("error", str(exc)))

    await asyncio.gather(_issue(), _issue())

    created_total = sum(r[1] for r in results if r[0] == "ok")
    assert created_total == 1, f"expected exactly one invoice created across both runs, got {results}"

    async with Session() as check:
        invoices = (
            await check.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == made["athlete_ids"][0]))
        ).scalars().all()
        assert len(invoices) == 1, "exactly one invoice must survive concurrently"
