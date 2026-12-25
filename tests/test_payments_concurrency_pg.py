"""Postgres-only concurrency tests for Keuangan Tahap 3 (kontrak pembayaran.md):

  - two parents submitting proof for the same invoice at once -> exactly one
    submission wins, the invoice ends up locked by exactly one of them.
  - receipt numbering (KW-YYYYMM-NNNN) stays sequential and gap-free when
    several submissions are accepted concurrently in the same review month.

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tpb_x \\
        uv run pytest tests/test_payments_concurrency_pg.py -q -s
"""
import asyncio
import io
import os
import uuid
from datetime import date

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.finance import payments_service
from app.api.v1.registration.service import club_today
from app.models.finance import (
    FinanceInvoice,
    FinancePaymentSubmission,
    FinancePaymentSubmissionInvoice,
    FinanceTariffPrice,
    FinanceTariffVersion,
)
from app.models.registration import Athlete
from app.models.training import ClassLevel, Program, ProgramLevel, TrainingTier
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="set PG_CONCURRENCY_URL to run this against a throwaway db"
)

FEB_2027 = date(2027, 2, 1)
DUE = date(2027, 2, 10)


class _FakeUpload:
    """A stand-in for FastAPI's UploadFile: payments_service._store_proof only
    ever calls `.read(n)` on it (via storage.read_upload_capped)."""

    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)

    async def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)


def _tiny_jpeg() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (10, 200, 10)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
async def pg(tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PRIVATE_UPLOAD_DIR", str(tmp_path))

    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=10)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {
        "tier_ids": [], "level_ids": [], "program_ids": [], "parent_ids": [], "athlete_ids": [],
        "invoice_ids": [], "submission_ids": [],
    }

    yield Session, made

    async with Session() as s:
        await s.execute(
            delete(FinancePaymentSubmissionInvoice)
            .where(FinancePaymentSubmissionInvoice.submission_id.in_(made["submission_ids"]))
        )
        await s.execute(delete(FinancePaymentSubmission).where(FinancePaymentSubmission.id.in_(made["submission_ids"])))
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


async def _ensure_bank_account(Session):
    from app.models.audit import AppSetting

    keys = {
        "finance_bank_name": "Bank Allstar PG",
        "finance_bank_account_number": "99988877",
        "finance_bank_account_holder": "Yayasan Allstar",
    }
    async with Session() as s:
        existing = {
            row.key: row for row in (
                await s.execute(select(AppSetting).where(AppSetting.key.in_(keys)))
            ).scalars().all()
        }
        for key, value in keys.items():
            if key in existing:
                existing[key].value = value
            else:
                s.add(AppSetting(id=uuid.uuid4(), key=key, value=value, type="string"))
        await s.commit()


async def _setup_family(Session, made, *, n_athletes=1):
    await _ensure_bank_account(Session)
    async with Session() as setup:
        tier = TrainingTier(id=uuid.uuid4(), name=f"PBpg tier {uuid.uuid4().hex[:6]}", order_index=0)
        setup.add(tier)
        await setup.flush()
        level = ClassLevel(id=uuid.uuid4(), name=f"PBpg level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
        program = Program(
            id=uuid.uuid4(), name=f"PBpg program {uuid.uuid4().hex[:6]}", kind="regular", order_index=0,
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
            id=uuid.uuid4(), name="Ortu PG Pembayaran", email=f"pbpgparent-{uuid.uuid4().hex[:8]}@example.com",
            status="active", is_verified=True, password_hash=None,
        )
        setup.add(parent)
        await setup.flush()

        athletes = []
        for i in range(n_athletes):
            athlete = Athlete(
                id=uuid.uuid4(), account_id=parent.id, is_self=False, name=f"Anak PG {i}",
                birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
                program_id=program.id, status="active", level_id=level.id, decided_at=None,
            )
            setup.add(athlete)
            athletes.append(athlete)
        await setup.flush()

        invoices = []
        for athlete in athletes:
            inv = FinanceInvoice(
                id=uuid.uuid4(), athlete_id=athlete.id, period_month=FEB_2027, program_id=program.id,
                class_level_id=level.id, amount=350000, due_date=DUE, status="belum",
            )
            setup.add(inv)
            invoices.append(inv)
        await setup.commit()

        made["tier_ids"].append(tier.id)
        made["level_ids"].append(level.id)
        made["program_ids"].append(program.id)
        made["parent_ids"].append(parent.id)
        made["athlete_ids"].extend(a.id for a in athletes)
        made["invoice_ids"].extend(i.id for i in invoices)
        return parent, invoices


@pytest.mark.asyncio
async def test_two_parents_submitting_the_same_invoice_leave_exactly_one_winner(pg):
    """kontrak pembayaran.md §Domain: "two parents submitting the same
    invoice at once -> exactly one wins ... the other gets 409"."""
    Session, made = pg
    parent, invoices = await _setup_family(Session, made, n_athletes=1)
    invoice_id = invoices[0].id

    results = []

    async def _submit(sender_name: str):
        async with Session() as s:
            user = await s.get(User, parent.id)
            try:
                result = await payments_service.submit_payment(
                    s, user, [invoice_id], sender_name, club_today(), _FakeUpload(_tiny_jpeg()),
                )
                results.append(("ok", result.id))
            except Exception as exc:  # noqa: BLE001 - captured for assertion
                results.append(("error", getattr(exc, "code", str(exc))))

    await asyncio.gather(_submit("Ayah"), _submit("Ibu"))

    oks = [r for r in results if r[0] == "ok"]
    errors = [r for r in results if r[0] == "error"]
    assert len(oks) == 1, f"expected exactly one winning submission, got {results}"
    assert len(errors) == 1
    assert errors[0][1] == "INVOICE_LOCKED"

    made["submission_ids"].append(oks[0][1])

    async with Session() as check:
        invoice = await check.get(FinanceInvoice, invoice_id)
        assert invoice.pending_submission_id == oks[0][1]
        count = (
            await check.execute(
                select(FinancePaymentSubmissionInvoice)
                .where(FinancePaymentSubmissionInvoice.invoice_id == invoice_id)
            )
        ).scalars().all()
        assert len(count) == 1, "exactly one pivot row must survive concurrently"


@pytest.mark.asyncio
async def test_concurrent_accepts_assign_sequential_gap_free_receipt_numbers(pg):
    """kontrak pembayaran.md §Domain: receipt_no format KW-YYYYMM-NNNN,
    "sequential without gaps under concurrency"."""
    Session, made = pg
    parent, invoices = await _setup_family(Session, made, n_athletes=4)

    submission_ids = []
    async with Session() as setup:
        for inv in invoices:
            sub_id = uuid.uuid4()
            setup.add(FinancePaymentSubmission(
                id=sub_id, family_root_user_id=parent.id, submitted_by=parent.id,
                sender_name="Ortu PG Pembayaran", transfer_date=FEB_2027, total_amount=inv.amount,
                reference=f"IURAN-PG-{uuid.uuid4().hex[:4]}", proof_content_type="image/jpeg",
                proof_ext="jpg", proof_size_bytes=10, status="menunggu",
            ))
            await setup.flush()
            setup.add(FinancePaymentSubmissionInvoice(submission_id=sub_id, invoice_id=inv.id))
            inv_row = await setup.get(FinanceInvoice, inv.id)
            inv_row.pending_submission_id = sub_id
            submission_ids.append(sub_id)
        await setup.commit()
    made["submission_ids"].extend(submission_ids)

    async def _accept(submission_id):
        async with Session() as s:
            await payments_service.accept_payment(s, submission_id, actor_id=None)

    await asyncio.gather(*[_accept(sid) for sid in submission_ids])

    async with Session() as check:
        receipt_nos = sorted(
            (
                await check.execute(
                    select(FinancePaymentSubmission.receipt_no)
                    .where(FinancePaymentSubmission.id.in_(submission_ids))
                )
            ).scalars().all()
        )
    assert len(set(receipt_nos)) == len(receipt_nos), f"receipt numbers must be unique: {receipt_nos}"
    suffixes = sorted(int(no.rsplit("-", 1)[1]) for no in receipt_nos)
    assert suffixes == list(range(suffixes[0], suffixes[0] + len(suffixes))), (
        f"receipt numbers must be sequential without gaps: {receipt_nos}"
    )
