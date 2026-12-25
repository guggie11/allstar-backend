"""Keuangan Tahap 1 — Tarif (kontrak tarif.md), /api/v1/finance.

Only super-admin holds finance.read/finance.update today (contract §API:
"NOT coach/head-coach unless existing seed patterns say otherwise" — no
pattern says otherwise, so this stays super-admin only, same as audit.read
and settings.manage).
"""
import uuid
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from app.api.deps import get_db, require_permission
from app.api.v1.finance import payments_service, service
from app.core.audit import audit_after_commit
from app.core.exceptions import AppException
from app.schemas.common import SuccessResponse
from app.schemas.finance import (
    BankAccountIn,
    BankAccountOut,
    BulkInvoiceIn,
    BulkInvoiceOut,
    CancelResultOut,
    InvoiceDetailOut,
    InvoiceListOut,
    InvoiceOut,
    InvoicePatchIn,
    IssueInvoicesIn,
    IssueInvoicesOut,
    PaymentDetailOut,
    PaymentQueueOut,
    RejectPaymentIn,
    RemindInvoiceIn,
    RemindInvoiceOut,
    ScheduleResultOut,
    TariffScheduleIn,
    TariffsOut,
)

router = APIRouter(prefix="/finance", tags=["finance"])

READ = require_permission("finance.read")
UPDATE = require_permission("finance.update")


def _actor(user: dict) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(user.get("sub")))
    except (ValueError, TypeError):
        return None


@router.get("/tariffs", response_model=SuccessResponse[TariffsOut])
async def get_tariffs(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await service.get_tariffs(db))


@router.post("/tariffs", response_model=SuccessResponse[ScheduleResultOut], status_code=201)
async def schedule_tariff(
    payload: TariffScheduleIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    version = await service.schedule_tariff(db, payload, _actor(user))
    await audit_after_commit(
        db, user_id=user.get("sub"), action="schedule", module="finance",
        entity_id=str(version.id), request=request,
        new_value={
            "effective_month": version.effective_month.isoformat(),
            "pair_count": len(version.prices),
            "notify_parents": version.notify_parents,
            "notified_count": version.notified_count,
        },
    )
    return SuccessResponse(data=ScheduleResultOut(
        id=version.id, effective_month=version.effective_month, status="TERJADWAL",
        notified_count=version.notified_count,
    ))


@router.post("/tariffs/{version_id}/cancel", response_model=SuccessResponse[CancelResultOut])
async def cancel_tariff(
    version_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    version = await service.cancel_tariff(db, version_id)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="cancel", module="finance",
        entity_id=str(version.id), request=request,
        new_value={"effective_month": version.effective_month.isoformat()},
    )
    return SuccessResponse(data=CancelResultOut(id=version.id, status="DIBATALKAN"))


# ═══════════════════════════════════════════════════════════════════════════
# Keuangan Tahap 2 — Kelola iuran (kontrak kelola-iuran.md)
# ═══════════════════════════════════════════════════════════════════════════


def _invoice_out(invoice) -> InvoiceOut:
    return InvoiceOut(
        id=invoice.id, athlete_id=invoice.athlete_id, period_month=invoice.period_month,
        amount=invoice.amount, status=invoice.status, paid_at=invoice.paid_at,
        paid_note=invoice.paid_note, waived_reason=invoice.waived_reason,
        due_date=invoice.due_date, last_reminded_at=invoice.last_reminded_at,
    )


@router.get("/invoices", response_model=SuccessResponse[InvoiceListOut])
async def get_invoices(
    month: date,
    status: str | None = None,
    level_id: uuid.UUID | None = None,
    q: str | None = None,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(READ),
):
    data = await service.list_invoices(db, month=month, status=status, level_id=level_id, q=q)
    return SuccessResponse(data=data)


@router.get("/invoices/athletes/{athlete_id}", response_model=SuccessResponse[InvoiceDetailOut])
async def get_invoice_athlete_detail(
    athlete_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(READ),
):
    return SuccessResponse(data=await service.get_invoice_detail(db, athlete_id))


@router.patch("/invoices/{invoice_id}", response_model=SuccessResponse[InvoiceOut])
async def patch_invoice(
    invoice_id: uuid.UUID,
    payload: InvoicePatchIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    invoice = await service.update_invoice_status(db, invoice_id, payload, _actor(user))
    await audit_after_commit(
        db, user_id=user.get("sub"), action="status", module="finance-invoice",
        entity_id=str(invoice.id), request=request,
        new_value=payload.model_dump(exclude_unset=True, mode="json"),
    )
    return SuccessResponse(data=_invoice_out(invoice))


@router.post("/invoices/bulk", response_model=SuccessResponse[BulkInvoiceOut])
async def bulk_invoices(
    payload: BulkInvoiceIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    result = await service.bulk_mark_lunas(db, payload.ids, _actor(user))
    await audit_after_commit(
        db, user_id=user.get("sub"), action="bulk-lunas", module="finance-invoice",
        entity_id="bulk", request=request,
        new_value={"count": len(payload.ids), "updated": result["updated"]},
    )
    return SuccessResponse(data=result)


@router.post("/invoices/remind", response_model=SuccessResponse[RemindInvoiceOut])
async def remind_invoices(
    payload: RemindInvoiceIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    result = await service.remind_invoices(db, payload.ids)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="remind", module="finance-invoice",
        entity_id="bulk", request=request,
        new_value={"count": len(payload.ids), "sent": result["sent"]},
    )
    return SuccessResponse(data=result)


@router.post("/invoices/issue", response_model=SuccessResponse[IssueInvoicesOut], status_code=201)
async def issue_invoices(
    payload: IssueInvoicesIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    result = await service.issue_invoices(db, payload.month)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="issue", module="finance-invoice",
        entity_id=payload.month.isoformat(), request=request,
        new_value=result.model_dump(mode="json"),
    )
    return SuccessResponse(data=result)


# ═══════════════════════════════════════════════════════════════════════════
# Keuangan Tahap 3 — Pembayaran (kontrak pembayaran.md), admin side
# ═══════════════════════════════════════════════════════════════════════════


def _serve_private(path: Path, content_type: str, filename: str) -> StreamingResponse:
    """Same private/no-store/nosniff/inline headers as family/router.py's
    `_serve_file` — duplicated rather than imported to keep the finance
    package free of a reverse dependency on the family package.
    """
    if not path.exists():
        raise AppException("FILE_NOT_FOUND", "Berkas tidak ditemukan.", 404)
    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="{filename}"',
    }
    if content_type == "application/pdf":
        headers["Content-Security-Policy"] = "sandbox"

    def _iter():
        with open(path, "rb") as f:
            yield from iter(lambda: f.read(65536), b"")

    return StreamingResponse(_iter(), media_type=content_type, headers=headers)


@router.get("/bank-account", response_model=SuccessResponse[BankAccountOut | None])
async def get_bank_account(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await payments_service.get_bank_account(db))


@router.put("/bank-account", response_model=SuccessResponse[BankAccountOut])
async def put_bank_account(
    payload: BankAccountIn, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    result = await payments_service.update_bank_account(db, payload, _actor(user))
    await audit_after_commit(
        db, user_id=user.get("sub"), action="update", module="finance-bank-account",
        entity_id="bank_account", request=request, new_value={"bank_name": result.bank_name},
    )
    return SuccessResponse(data=result, message="Rekening pembayaran disimpan")


@router.get("/payments", response_model=SuccessResponse[PaymentQueueOut])
async def get_payment_queue(status: str | None = None, db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await payments_service.list_payment_queue(db, status))


@router.get("/payments/{submission_id}", response_model=SuccessResponse[PaymentDetailOut])
async def get_payment_detail(
    submission_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(READ),
):
    return SuccessResponse(data=await payments_service.get_payment_detail(db, submission_id))


@router.get("/payments/{submission_id}/proof")
async def get_payment_proof(
    submission_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(READ),
):
    sub, path = await payments_service.get_proof_file(db, submission_id)
    return _serve_private(path, sub.proof_content_type, f"bukti-transfer.{sub.proof_ext}")


@router.get("/payments/{submission_id}/receipt.pdf")
async def get_payment_receipt(
    submission_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(READ),
):
    pdf_bytes = await payments_service.render_receipt(db, submission_id)
    return StreamingResponse(
        iter([pdf_bytes]), media_type="application/pdf",
        headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'inline; filename="kuitansi.pdf"',
            "Content-Security-Policy": "sandbox",
        },
    )


@router.post("/payments/{submission_id}/accept", response_model=SuccessResponse[PaymentDetailOut])
async def accept_payment(
    submission_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    sub = await payments_service.accept_payment(db, submission_id, _actor(user))
    await audit_after_commit(
        db, user_id=user.get("sub"), action="accept", module="finance-payment",
        entity_id=str(sub.id), request=request, new_value={"receipt_no": sub.receipt_no},
    )
    return SuccessResponse(data=await payments_service.get_payment_detail(db, submission_id), message="Pembayaran diterima")


@router.post("/payments/{submission_id}/reject", response_model=SuccessResponse[PaymentDetailOut])
async def reject_payment(
    submission_id: uuid.UUID, payload: RejectPaymentIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    sub = await payments_service.reject_payment(db, submission_id, payload.reason, _actor(user))
    await audit_after_commit(
        db, user_id=user.get("sub"), action="reject", module="finance-payment",
        entity_id=str(sub.id), request=request, new_value={"reason": sub.reject_reason},
    )
    return SuccessResponse(data=await payments_service.get_payment_detail(db, submission_id), message="Pembayaran ditolak")


@router.post("/invoices/{invoice_id}/proof", response_model=SuccessResponse[PaymentDetailOut], status_code=201)
async def attach_invoice_proof(
    invoice_id: uuid.UUID, request: Request,
    sender_name: str = Form(...), transfer_date: date = Form(...), file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    from app.models.user import User

    actor = await db.get(User, uuid.UUID(str(user.get("sub"))))
    sub = await payments_service.attach_proof(db, invoice_id, sender_name, transfer_date, file, actor)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="attach_proof", module="finance-payment",
        entity_id=str(sub.id), request=request, new_value={"invoice_id": str(invoice_id), "receipt_no": sub.receipt_no},
    )
    return SuccessResponse(data=await payments_service.get_payment_detail(db, sub.id), message="Bukti dilampirkan")
