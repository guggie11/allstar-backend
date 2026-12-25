"""Keuangan Tahap 3 — Pembayaran orang tua (kontrak pembayaran.md).

Shared service layer for both sides of one submission's lifecycle: the
parent endpoints (mounted under /api/v1/family, same `_me` auth as the rest
of Profil anak/family) and the admin endpoints (mounted under
/api/v1/finance, gated on finance.read/finance.update — same pattern as
Keuangan Tahap 1/2).

Locking: FinanceInvoice.pending_submission_id IS the "locked for the other
parent" flag (contract §Domain). submit_payment() takes a `FOR UPDATE` lock
on every targeted invoice, sorted by id (same reasoning as members.bulk_move
and invoices.bulk_mark_lunas: two overlapping calls must lock rows in the
same order or risk a deadlock, never the reverse order), then re-checks
`status == 'belum' and pending_submission_id is None` for every one of them
before writing anything — so two parents racing to submit proof for the
same invoice always have exactly one winner; the loser's re-check (after
blocking on the lock) sees the column already set and gets a clean 409.
"""
import uuid
from datetime import date, datetime

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.family import service as family_service
from app.api.v1.registration.service import club_today, family_root_id
from app.core import storage
from app.core.exceptions import AppException
from app.core.pdf import ReceiptData, ReceiptLine, render_receipt_pdf
from app.models.audit import AppSetting
from app.models.finance import (
    FinanceInvoice,
    FinancePaymentSubmission,
    FinancePaymentSubmissionInvoice,
)
from app.models.notification import Notification
from app.models.rbac import Permission, Role, RolePermission, UserRole
from app.models.registration import Athlete
from app.models.user import User
from app.schemas.finance import (
    ActiveBillOut,
    BankAccountOut,
    ParentPaymentsPageOut,
    PaymentDetailOut,
    PaymentHistoryItemOut,
    PaymentKidOut,
    PaymentQueueItemOut,
    PaymentQueueLineOut,
    PaymentQueueOut,
    PaymentRulesOut,
    PaymentSummaryOut,
    RulePriceOut,
    SubmitPaymentOut,
)

MAX_PROOF_BYTES = 10 * 1024 * 1024  # contract §Domain: proof <= 10 MB
_MONTHS_ID = (
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
)
_MONTHS_UP3 = ("JAN", "FEB", "MAR", "APR", "MEI", "JUN", "JUL", "AGU", "SEP", "OKT", "NOV", "DES")
#: Deterministic kid-card palette (contract: coloured avatar chips), indexed
#: by the family's existing child order (`_family_athletes_ordered`).
_KID_COLORS = ("#D94F3D", "#2F6FED", "#1FA679", "#C98A1F", "#8552D9", "#D94F91")

CLUB_NAME = "ALLSTAR Inline Skate Club"


def _month_label(d: date) -> str:
    return f"{_MONTHS_ID[d.month - 1]} {d.year}"


def _initials(name: str) -> str:
    return "".join(w[0] for w in name.split() if w).upper()


def _rupiah(amount: int) -> str:
    return f"Rp {amount:,}".replace(",", ".")


# ── Bank account (kontrak §Domain: "owner-editable, NOT hardcoded") ────────

_BANK_KEYS = {
    "bank_name": "finance_bank_name",
    "account_number": "finance_bank_account_number",
    "account_holder": "finance_bank_account_holder",
}


async def get_bank_account(db: AsyncSession) -> BankAccountOut | None:
    rows = (
        await db.execute(select(AppSetting).where(AppSetting.key.in_(_BANK_KEYS.values())))
    ).scalars().all()
    by_key = {r.key: (r.value or "").strip() for r in rows}
    values = {field: by_key.get(key, "") for field, key in _BANK_KEYS.items()}
    if not all(values.values()):
        return None
    return BankAccountOut(**values)


async def update_bank_account(db: AsyncSession, payload, actor_id: uuid.UUID | None) -> BankAccountOut:
    rows = (
        await db.execute(select(AppSetting).where(AppSetting.key.in_(_BANK_KEYS.values())))
    ).scalars().all()
    by_key = {r.key: r for r in rows}
    new_values = {
        "bank_name": payload.bank_name.strip(),
        "account_number": payload.account_number.strip(),
        "account_holder": payload.account_holder.strip(),
    }
    for field, value in new_values.items():
        key = _BANK_KEYS[field]
        setting = by_key.get(key)
        if setting is None:
            # First-ever write before seed_settings ran (e.g. a migration
            # applied without a server restart yet) — create it rather than 404.
            setting = AppSetting(id=uuid.uuid4(), key=key, value=value, type="string")
            db.add(setting)
        else:
            setting.value = value
        setting.updated_by = actor_id
    await db.commit()
    return BankAccountOut(**new_values)


# ── Parent page (GET /api/v1/family/payments) ──────────────────────────────


async def _family_athletes(db: AsyncSession, root: uuid.UUID) -> list[Athlete]:
    return list(
        (
            await db.execute(
                select(Athlete).where(Athlete.account_id == root, Athlete.status != "draft")
                .order_by(Athlete.created_at, Athlete.name)
            )
        ).scalars().all()
    )


async def _current_invoice_map(db: AsyncSession, athlete_ids: list[uuid.UUID], month: date) -> dict[uuid.UUID, FinanceInvoice]:
    if not athlete_ids:
        return {}
    rows = (
        await db.execute(
            select(FinanceInvoice).where(
                FinanceInvoice.athlete_id.in_(athlete_ids), FinanceInvoice.period_month == month,
            )
        )
    ).scalars().all()
    return {inv.athlete_id: inv for inv in rows}


def _display_status(inv: FinanceInvoice | None, today: date) -> str:
    if inv is None:
        return "none"
    if inv.pending_submission_id is not None:
        return "menunggu"
    if inv.status == "lunas":
        return "lunas"
    if inv.status == "dispensasi":
        return "dispensasi"
    return "terlambat" if today > inv.due_date else "belum"


async def get_parent_payments(db: AsyncSession, user: User) -> ParentPaymentsPageOut:
    from app.api.v1.finance import service as finance_service

    root = await family_root_id(db, user.id)
    athletes = await _family_athletes(db, root)
    today = club_today()
    month = finance_service.month_start(today)

    current_map = await _current_invoice_map(db, [a.id for a in athletes], month)

    kids: list[PaymentKidOut] = []
    for idx, a in enumerate(athletes):
        fee = None
        if a.program_id and a.level_id:
            fee = await finance_service.price_for(db, a.program_id, a.level_id, month)
            if fee is None:
                # No tariff in force yet (e.g. Dec 2026, first tariff starts Feb 2027):
                # show the upcoming scheduled price instead of "—".
                for ahead in (1, 2, 3):
                    fee = await finance_service.price_for(
                        db, a.program_id, a.level_id, finance_service._add_months(month, ahead)
                    )
                    if fee is not None:
                        break
        class_text = None
        if a.level and a.program:
            class_text = f"{a.level.name} · {a.program.name}"
        kids.append(PaymentKidOut(
            athlete_id=a.id, name=a.name, initials=_initials(a.name),
            color=_KID_COLORS[idx % len(_KID_COLORS)], class_text=class_text, fee_month=fee,
            status=_display_status(current_map.get(a.id), today),
        ))
    color_by_athlete = {a.id: _KID_COLORS[idx % len(_KID_COLORS)] for idx, a in enumerate(athletes)}

    # Active bills: every still-`belum` invoice across the whole family,
    # including months before this one still unpaid (contract: "active bills
    # (belum invoices incl. locked ones with status menunggu)").
    athlete_ids = [a.id for a in athletes]
    by_id = {a.id: a for a in athletes}
    active_rows: list[FinanceInvoice] = []
    if athlete_ids:
        active_rows = list(
            (
                await db.execute(
                    select(FinanceInvoice)
                    .where(FinanceInvoice.athlete_id.in_(athlete_ids), FinanceInvoice.status == "belum")
                    .order_by(FinanceInvoice.period_month, FinanceInvoice.athlete_id)
                )
            ).scalars().all()
        )

    # Latest reject reason per invoice (contract: "late reject reason" shown
    # on the bill until a new submission is sent).
    reject_reasons: dict[uuid.UUID, str] = {}
    if active_rows:
        pivot_rows = (
            await db.execute(
                select(FinancePaymentSubmissionInvoice.invoice_id, FinancePaymentSubmission)
                .join(FinancePaymentSubmission, FinancePaymentSubmission.id == FinancePaymentSubmissionInvoice.submission_id)
                .where(
                    FinancePaymentSubmissionInvoice.invoice_id.in_([i.id for i in active_rows]),
                    FinancePaymentSubmission.status == "ditolak",
                )
                .order_by(FinancePaymentSubmission.created_at.desc())
            )
        ).all()
        for invoice_id, submission in pivot_rows:
            reject_reasons.setdefault(invoice_id, submission.reject_reason or "")

    active_bills: list[ActiveBillOut] = []
    for inv in active_rows:
        athlete = by_id.get(inv.athlete_id)
        if athlete is None:
            continue
        level_name = athlete.level.name if athlete.level else ""
        program_name = athlete.program.name if athlete.program else ""
        status = "menunggu" if inv.pending_submission_id is not None else (
            "terlambat" if today > inv.due_date else "belum"
        )
        active_bills.append(ActiveBillOut(
            invoice_id=inv.id, athlete_id=athlete.id, athlete_name=athlete.name,
            athlete_initials=_initials(athlete.name), color=color_by_athlete.get(athlete.id, _KID_COLORS[0]),
            title=f"Iuran {_month_label(inv.period_month)}",
            program_level_text=f"{program_name} · {level_name}" if program_name or level_name else "",
            due_date=inv.due_date, amount=inv.amount, status=status,
            reject_reason=reject_reasons.get(inv.id),
        ))

    total_unpaid = sum(b.amount for b in active_bills if b.status in ("belum", "terlambat"))
    pending_bills = [b for b in active_bills if b.status == "menunggu"]
    pending_amount = sum(b.amount for b in pending_bills)
    late = [b for b in active_bills if b.status == "terlambat"]
    late_text = (
        ", ".join(f"{b.athlete_name} Rp {b.amount:,}".replace(",", ".") for b in late)
        if late else "Tidak ada tagihan terlambat"
    )
    upcoming_due = sorted({b.due_date for b in active_bills if b.status == "belum" and b.due_date >= today})
    next_due = upcoming_due[0] if upcoming_due else None

    summary = PaymentSummaryOut(
        total_unpaid=total_unpaid, late_text=late_text, pending_count=len(pending_bills),
        pending_amount=pending_amount, next_due=next_due,
    )

    # History
    submissions = list(
        (
            await db.execute(
                select(FinancePaymentSubmission)
                .where(FinancePaymentSubmission.family_root_user_id == root)
                .order_by(FinancePaymentSubmission.created_at.desc())
            )
        ).scalars().all()
    )
    history: list[PaymentHistoryItemOut] = []
    for sub in submissions:
        months = sorted({piv.invoice.period_month for piv in sub.invoices})
        kid_rows = sorted(
            {(piv.invoice.athlete.id, piv.invoice.athlete.name) for piv in sub.invoices if piv.invoice.athlete},
            key=lambda pair: pair[1],
        )
        title = "Iuran " + ", ".join(_month_label(m) for m in months) if months else "Iuran"
        history.append(PaymentHistoryItemOut(
            submission_id=sub.id, date=sub.transfer_date, title=title,
            kids_text=", ".join(name for _id, name in kid_rows), kid_ids=[kid_id for kid_id, _name in kid_rows],
            amount=sub.total_amount, status=sub.status,
            reject_reason=sub.reject_reason, receipt_available=sub.status == "diterima",
        ))

    rules = await _payment_rules(db)
    bank_account = await get_bank_account(db)

    return ParentPaymentsPageOut(
        kids=kids, summary=summary, active_bills=active_bills, history=history,
        rules=rules, bank_account=bank_account, sender_name_default=user.name,
    )


async def _payment_rules(db: AsyncSession) -> PaymentRulesOut:
    from app.api.v1.finance import service as finance_service

    today = club_today()
    pairs = await finance_service._open_pairs(db)
    versions = await finance_service._all_versions(db)
    current, _scheduled, _statuses = finance_service._classify(versions, finance_service.month_start(today))
    price_map = finance_service._price_map(current)
    prices = [
        RulePriceOut(program_name=p.name, class_level_name=lv.name, amount=price_map[(p.id, lv.id)])
        for p, lv in pairs if (p.id, lv.id) in price_map
    ]
    return PaymentRulesOut(due_day=finance_service.DUE_DAY, prices=prices)


# ── Submit payment (POST /api/v1/family/payments) ──────────────────────────


def _validation(message: str) -> AppException:
    return AppException("VALIDATION_ERROR", message, 422)


def _locked_conflict() -> AppException:
    return AppException("INVOICE_LOCKED", "Tagihan ini sudah dikirim buktinya.", 409)


async def _store_proof(submission_id: uuid.UUID, upload) -> tuple[str, str, int]:
    """Validate + store a proof file (contract §Domain: jpg/png/webp/pdf,
    <=10MB). Returns (content_type, ext, size_bytes)."""
    raw = await storage.read_upload_capped(upload)
    if not raw:
        raise _validation("Bukti transfer wajib diunggah.")
    if storage.is_pdf(raw):
        storage.save_payment_proof_pdf(submission_id, raw)
        return "application/pdf", "pdf", len(raw)
    processed = storage.detect_and_process_image(raw)
    storage.save_payment_proof_image(submission_id, processed)
    return "image/jpeg", "jpg", len(raw)


def _reference(athletes: list[Athlete], month: date) -> str:
    initials = sorted({_initials(a.name) for a in athletes})
    return f"IURAN-{'-'.join(initials)}-{_MONTHS_UP3[month.month - 1]}"


async def submit_payment(
    db: AsyncSession, user: User, invoice_ids: list[uuid.UUID],
    sender_name: str, transfer_date: date, file,
) -> SubmitPaymentOut:
    root = await family_root_id(db, user.id)
    today = club_today()

    if not invoice_ids:
        raise _validation("Pilih minimal satu tagihan.")
    if not sender_name or not sender_name.strip():
        raise _validation("Nama pengirim wajib diisi.")
    if transfer_date > today:
        raise _validation("Tanggal transfer tidak boleh di masa depan.")

    bank_account = await get_bank_account(db)
    if bank_account is None:
        raise AppException(
            "BANK_ACCOUNT_NOT_SET", "Rekening klub belum diatur. Hubungi admin.", 422,
        )

    unique_ids = sorted(set(invoice_ids))  # sorted: same lock order every time, no deadlocks
    invoices = (
        await db.execute(select(FinanceInvoice).where(FinanceInvoice.id.in_(unique_ids)).with_for_update())
    ).scalars().all()
    by_id = {inv.id: inv for inv in invoices}
    missing = [i for i in unique_ids if i not in by_id]
    if missing:
        raise AppException("INVOICE_NOT_FOUND", "Tagihan tidak ditemukan.", 404)

    athletes = (
        await db.execute(select(Athlete).where(Athlete.id.in_({inv.athlete_id for inv in invoices})))
    ).scalars().all()
    athlete_map = {a.id: a for a in athletes}
    for inv in invoices:
        athlete = athlete_map.get(inv.athlete_id)
        if athlete is None or athlete.account_id != root:
            raise AppException("FORBIDDEN", "Tagihan ini bukan milik keluarga Anda.", 403)
        if inv.status != "belum" or inv.pending_submission_id is not None:
            raise _locked_conflict()

    submission_id = uuid.uuid4()
    content_type, ext, size_bytes = await _store_proof(submission_id, file)

    total = sum(inv.amount for inv in invoices)
    reference = _reference([athlete_map[inv.athlete_id] for inv in invoices], min(inv.period_month for inv in invoices))

    submission = FinancePaymentSubmission(
        id=submission_id, family_root_user_id=root, submitted_by=user.id,
        sender_name=sender_name.strip(), transfer_date=transfer_date, total_amount=total,
        reference=reference, proof_content_type=content_type, proof_ext=ext, proof_size_bytes=size_bytes,
        status="menunggu",
    )
    try:
        db.add(submission)
        await db.flush()
        for inv in invoices:
            db.add(FinancePaymentSubmissionInvoice(submission_id=submission_id, invoice_id=inv.id))
            inv.pending_submission_id = submission_id
        await db.commit()
    except Exception:
        await db.rollback()
        storage.remove_payment_proof(submission_id, ext)
        raise

    await _notify_finance_update(
        db, title="Bukti transfer iuran menunggu verifikasi",
        message=f"{user.name} mengirim bukti transfer iuran ({reference}).",
    )
    return SubmitPaymentOut(id=submission.id, status="menunggu", reference=reference, total_amount=total)


# ── Notifications to finance.update holders ────────────────────────────────


async def _finance_update_user_ids(db: AsyncSession) -> set[uuid.UUID]:
    """Every account that holds finance.update, plus every super-admin (the
    same bypass api/deps.require_permission grants) — contract: "New
    submission -> in-app notification to every user with finance.update".
    """
    direct = (
        await db.execute(
            select(UserRole.user_id)
            .join(Role, Role.id == UserRole.role_id)
            .join(RolePermission, RolePermission.role_id == Role.id)
            .join(Permission, Permission.id == RolePermission.permission_id)
            .where(Permission.slug == "finance.update", Role.is_active.is_(True))
        )
    ).scalars().all()
    admins = (
        await db.execute(
            select(UserRole.user_id).join(Role, Role.id == UserRole.role_id)
            .where(Role.slug == "super-admin", Role.is_active.is_(True))
        )
    ).scalars().all()
    return set(direct) | set(admins)


async def _notify_finance_update(db: AsyncSession, *, title: str, message: str) -> int:
    user_ids = await _finance_update_user_ids(db)
    for uid in sorted(user_ids):
        db.add(Notification(id=uuid.uuid4(), user_id=uid, title=title, message=message, type="info", link=None))
    if user_ids:
        await db.commit()
    return len(user_ids)


# ── Admin queue / detail / accept / reject ──────────────────────────────────


def _queue_item(sub: FinancePaymentSubmission) -> PaymentQueueItemOut:
    return PaymentQueueItemOut(
        id=sub.id, family_root_user_id=sub.family_root_user_id, sender_name=sub.sender_name,
        transfer_date=sub.transfer_date, total_amount=sub.total_amount, reference=sub.reference,
        status=sub.status, created_at=sub.created_at,
        lines=[
            PaymentQueueLineOut(
                invoice_id=piv.invoice_id, athlete_name=piv.invoice.athlete.name if piv.invoice.athlete else "",
                period_month=piv.invoice.period_month, amount=piv.invoice.amount,
            )
            for piv in sub.invoices
        ],
    )


async def list_payment_queue(db: AsyncSession, status: str | None) -> PaymentQueueOut:
    stmt = select(FinancePaymentSubmission).options(
        selectinload(FinancePaymentSubmission.invoices).selectinload(FinancePaymentSubmissionInvoice.invoice)
        .selectinload(FinanceInvoice.athlete),
    ).order_by(FinancePaymentSubmission.created_at.desc())
    if status is not None:
        stmt = stmt.where(FinancePaymentSubmission.status == status)
    rows = (await db.execute(stmt)).scalars().all()
    pending_count = (
        await db.execute(
            select(func.count()).select_from(FinancePaymentSubmission)
            .where(FinancePaymentSubmission.status == "menunggu")
        )
    ).scalar_one()
    return PaymentQueueOut(rows=[_queue_item(s) for s in rows], pending_count=pending_count)


def _submission_not_found() -> AppException:
    return AppException("PAYMENT_NOT_FOUND", "Bukti pembayaran tidak ditemukan.", 404)


async def _get_submission(db: AsyncSession, submission_id: uuid.UUID) -> FinancePaymentSubmission:
    sub = (
        await db.execute(
            select(FinancePaymentSubmission)
            .options(
                selectinload(FinancePaymentSubmission.invoices).selectinload(FinancePaymentSubmissionInvoice.invoice)
                .selectinload(FinanceInvoice.athlete),
            )
            .where(FinancePaymentSubmission.id == submission_id)
        )
    ).scalar_one_or_none()
    if sub is None:
        raise _submission_not_found()
    return sub


async def get_payment_detail(db: AsyncSession, submission_id: uuid.UUID) -> PaymentDetailOut:
    sub = await _get_submission(db, submission_id)
    base = _queue_item(sub)
    return PaymentDetailOut(
        **base.model_dump(), reject_reason=sub.reject_reason, reviewed_at=sub.reviewed_at,
        receipt_no=sub.receipt_no, proof_content_type=sub.proof_content_type,
    )


async def get_proof_file(db: AsyncSession, submission_id: uuid.UUID):
    sub = await db.get(FinancePaymentSubmission, submission_id)
    if sub is None:
        raise _submission_not_found()
    return sub, storage.payment_proof_path(submission_id, sub.proof_ext)


#: Namespaced advisory-lock key for receipt numbering, so it never collides
#: with the tariff-schedule lock in finance/service.py (different constant).
_RECEIPT_LOCK_NS = 0x4B57  # "KW"


async def _lock_receipt_month(db: AsyncSession, yyyymm: int) -> None:
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:ns, :k)"), {"ns": _RECEIPT_LOCK_NS, "k": yyyymm})


async def _next_receipt_no(db: AsyncSession, review_date: date) -> str:
    """KW-YYYYMM-NNNN, sequential without gaps under concurrency (contract
    §Domain) — the advisory lock serializes every accept() in the same
    review month so the COUNT+1 below never races another accept().
    """
    yyyymm = review_date.year * 100 + review_date.month
    await _lock_receipt_month(db, yyyymm)
    prefix = f"KW-{review_date:%Y%m}-"
    count = (
        await db.execute(
            select(func.count()).select_from(FinancePaymentSubmission)
            .where(FinancePaymentSubmission.receipt_no.like(f"{prefix}%"))
        )
    ).scalar_one()
    return f"{prefix}{count + 1:04d}"


async def accept_payment(db: AsyncSession, submission_id: uuid.UUID, actor_id: uuid.UUID | None) -> FinancePaymentSubmission:
    sub = (
        await db.execute(
            select(FinancePaymentSubmission).where(FinancePaymentSubmission.id == submission_id).with_for_update()
        )
    ).scalar_one_or_none()
    if sub is None:
        raise _submission_not_found()
    if sub.status != "menunggu":
        raise AppException("PAYMENT_NOT_PENDING", "Bukti ini sudah ditinjau.", 409)

    today = club_today()
    receipt_no = await _next_receipt_no(db, today)
    sub.status = "diterima"
    sub.reviewed_by = actor_id
    sub.reviewed_at = datetime.combine(today, datetime.min.time())
    sub.receipt_no = receipt_no

    pivots = (
        await db.execute(
            select(FinancePaymentSubmissionInvoice)
            .where(FinancePaymentSubmissionInvoice.submission_id == submission_id)
            .options(selectinload(FinancePaymentSubmissionInvoice.invoice))
        )
    ).scalars().all()
    for piv in pivots:
        inv = piv.invoice
        inv.status = "lunas"
        inv.paid_at = sub.transfer_date
        inv.paid_note = "transfer"
        inv.pending_submission_id = None
        inv.updated_by = actor_id

    await db.commit()
    await db.refresh(sub)

    family_ids = await family_service.family_member_ids(db, sub.family_root_user_id)
    for account_id in family_ids:
        db.add(Notification(
            id=uuid.uuid4(), user_id=account_id, title="Pembayaran diterima",
            message=f"Pembayaran {sub.reference} diterima. Kuitansi {receipt_no} tersedia.",
            type="success", link=None,
        ))
    await db.commit()
    return sub


async def reject_payment(
    db: AsyncSession, submission_id: uuid.UUID, reason: str, actor_id: uuid.UUID | None,
) -> FinancePaymentSubmission:
    if not reason or not reason.strip():
        raise _validation("Alasan penolakan wajib diisi.")
    sub = (
        await db.execute(
            select(FinancePaymentSubmission).where(FinancePaymentSubmission.id == submission_id).with_for_update()
        )
    ).scalar_one_or_none()
    if sub is None:
        raise _submission_not_found()
    if sub.status != "menunggu":
        raise AppException("PAYMENT_NOT_PENDING", "Bukti ini sudah ditinjau.", 409)

    sub.status = "ditolak"
    sub.reject_reason = reason.strip()
    sub.reviewed_by = actor_id
    sub.reviewed_at = datetime.combine(club_today(), datetime.min.time())

    pivots = (
        await db.execute(
            select(FinancePaymentSubmissionInvoice)
            .where(FinancePaymentSubmissionInvoice.submission_id == submission_id)
            .options(selectinload(FinancePaymentSubmissionInvoice.invoice))
        )
    ).scalars().all()
    for piv in pivots:
        piv.invoice.pending_submission_id = None  # unlocked again — contract: stays `belum`

    await db.commit()
    await db.refresh(sub)

    family_ids = await family_service.family_member_ids(db, sub.family_root_user_id)
    for account_id in family_ids:
        db.add(Notification(
            id=uuid.uuid4(), user_id=account_id, title="Bukti transfer ditolak",
            message=f"Pembayaran {sub.reference} ditolak: {sub.reject_reason}",
            type="warning", link=None,
        ))
    await db.commit()
    return sub


# ── Admin attach proof to a single invoice ──────────────────────────────────


async def attach_proof(
    db: AsyncSession, invoice_id: uuid.UUID, sender_name: str, transfer_date: date, file, actor: User,
) -> FinancePaymentSubmission:
    """Admin attaches proof received outside the app (contract §Domain: 'e.g.
    proof sent via WhatsApp') — creates a submission already `diterima`."""
    if not sender_name or not sender_name.strip():
        raise _validation("Nama pengirim wajib diisi.")
    today = club_today()
    if transfer_date > today:
        raise _validation("Tanggal transfer tidak boleh di masa depan.")

    invoice = (
        await db.execute(select(FinanceInvoice).where(FinanceInvoice.id == invoice_id).with_for_update())
    ).scalar_one_or_none()
    if invoice is None:
        raise AppException("INVOICE_NOT_FOUND", "Tagihan tidak ditemukan.", 404)
    if invoice.status != "belum" or invoice.pending_submission_id is not None:
        raise _locked_conflict()

    athlete = await db.get(Athlete, invoice.athlete_id)
    submission_id = uuid.uuid4()
    content_type, ext, size_bytes = await _store_proof(submission_id, file)
    receipt_no = await _next_receipt_no(db, today)

    submission = FinancePaymentSubmission(
        id=submission_id, family_root_user_id=athlete.account_id if athlete else None, submitted_by=actor.id,
        sender_name=sender_name.strip(), transfer_date=transfer_date, total_amount=invoice.amount,
        reference=_reference([athlete] if athlete else [], invoice.period_month),
        proof_content_type=content_type, proof_ext=ext, proof_size_bytes=size_bytes,
        status="diterima", reviewed_by=actor.id,
        reviewed_at=datetime.combine(today, datetime.min.time()), receipt_no=receipt_no,
    )
    try:
        db.add(submission)
        await db.flush()
        db.add(FinancePaymentSubmissionInvoice(submission_id=submission_id, invoice_id=invoice.id))
        invoice.status = "lunas"
        invoice.paid_at = transfer_date
        invoice.paid_note = "transfer"
        invoice.pending_submission_id = None
        invoice.updated_by = actor.id
        await db.commit()
    except Exception:
        await db.rollback()
        storage.remove_payment_proof(submission_id, ext)
        raise
    await db.refresh(submission)

    if athlete is not None:
        family_ids = await family_service.family_member_ids(db, athlete.account_id)
        for account_id in family_ids:
            db.add(Notification(
                id=uuid.uuid4(), user_id=account_id, title="Pembayaran diterima",
                message=f"Pembayaran {submission.reference} diterima. Kuitansi {receipt_no} tersedia.",
                type="success", link=None,
            ))
        await db.commit()
    return submission


# ── Receipt PDF ──────────────────────────────────────────────────────────────


async def _family_display_name(db: AsyncSession, root: uuid.UUID) -> str:
    names = []
    for account_id in sorted(await family_service.family_member_ids(db, root), key=str):
        account = await db.get(User, account_id)
        if account is not None:
            names.append(account.name)
    return " dan ".join(names) if names else ""


async def render_receipt(db: AsyncSession, submission_id: uuid.UUID) -> bytes:
    sub = await _get_submission(db, submission_id)
    if sub.status != "diterima" or not sub.receipt_no:
        raise AppException("RECEIPT_NOT_AVAILABLE", "Kuitansi hanya tersedia untuk pembayaran yang diterima.", 409)

    lines = []
    for piv in sub.invoices:
        inv = piv.invoice
        athlete = inv.athlete
        program_name = athlete.program.name if athlete and athlete.program else ""
        level_name = athlete.level.name if athlete and athlete.level else ""
        lines.append(ReceiptLine(
            child_name=athlete.name if athlete else "",
            description=f"Iuran {_month_label(inv.period_month)}",
            program_level=f"{program_name} · {level_name}" if program_name or level_name else "",
            amount=inv.amount,
        ))

    received_from = sub.sender_name
    family_name = await _family_display_name(db, sub.family_root_user_id)
    if family_name and family_name != sub.sender_name:
        received_from = f"{sub.sender_name} ({family_name})"

    data = ReceiptData(
        club_name=CLUB_NAME, receipt_no=sub.receipt_no, issued_date=sub.reviewed_at.date() if sub.reviewed_at else club_today(),
        received_from=received_from, lines=lines, total=sub.total_amount, transfer_reference=sub.reference,
    )
    return render_receipt_pdf(data)


async def receipt_authorized_for_family(db: AsyncSession, submission_id: uuid.UUID, user: User) -> bytes:
    sub = await _get_submission(db, submission_id)
    root = await family_root_id(db, user.id)
    if sub.family_root_user_id != root:
        raise _submission_not_found()
    return await render_receipt(db, submission_id)


# ── Dispensation request (no structured form — contract §Domain deviation) ─


async def request_dispensation(db: AsyncSession, user: User, athlete_id: uuid.UUID | None, note: str | None) -> None:
    root = await family_root_id(db, user.id)
    athlete_name = None
    if athlete_id is not None:
        athlete = await db.get(Athlete, athlete_id)
        if athlete is None or athlete.account_id != root:
            raise AppException("ATHLETE_NOT_FOUND", "Data anak tidak ditemukan.", 404)
        athlete_name = athlete.name

    subject = f"untuk {athlete_name}" if athlete_name else "untuk keluarganya"
    message = f"{user.name} mengajukan keringanan {subject}."
    if note:
        message += f" Catatan: {note.strip()}"
    await _notify_finance_update(db, title="Pengajuan dispensasi iuran", message=message)
