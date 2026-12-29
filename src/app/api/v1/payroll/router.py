"""Honor Tahap 1 (kontrak honor-tahap1.md), /api/v1/payroll.

Reads are either `payroll.read` (everyone) or self (a coach/staff member
viewing their own contract, without payroll.read); writes always need
`payroll.update`. Bank numbers are masked unless the caller holds
`payroll.bank.read` or is viewing their own contract (contract
§Permissions).

Honor Tahap 2 (kontrak honor-tahap2.md) adds the period endpoints below:
`payroll.read` or self-after-approval to read, `payroll.update` to submit
or edit manual lines, `payroll.approve` to approve/return.
"""
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.api.deps import get_current_user, get_db, require_permission
from app.api.v1.finance.payments_service import CLUB_NAME
from app.api.v1.payroll import period_service, service
from app.core.audit import audit_after_commit
from app.core.exceptions import AppException
from app.core.pdf import SlipPdfData, SlipPdfLine, render_payroll_slip_pdf
from app.schemas.common import SuccessResponse
from app.schemas.payroll import (
    ComponentOut,
    ComponentPatchIn,
    ContractIn,
    ContractOut,
    ContractSummaryOut,
    CorrectionAcceptIn,
    CorrectionIn,
    CorrectionOut,
    CorrectionRejectIn,
    ManualLineIn,
    ManualLineOut,
    MeOut,
    MePeriodDetailOut,
    PeriodListRowOut,
    PeriodOut2,
    PersonDetailOut,
    PersonType,
    ReturnRunIn,
    SettingsIn,
    SettingsOut,
)

router = APIRouter(prefix="/payroll", tags=["payroll"])

READ = require_permission("payroll.read")
UPDATE = require_permission("payroll.update")
APPROVE = require_permission("payroll.approve")


def _actor(user: dict) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(user.get("sub")))
    except (ValueError, TypeError):
        return None


def _actor_required(user: dict) -> uuid.UUID:
    actor = _actor(user)
    if actor is None:
        raise AppException(code="UNAUTHORIZED", message="Sesi tidak valid", status_code=401)
    return actor


@router.get("/settings", response_model=SuccessResponse[SettingsOut])
async def get_settings(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await service.get_settings(db))


@router.put("/settings", response_model=SuccessResponse[SettingsOut])
async def put_settings(
    payload: SettingsIn, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    result = await service.update_settings(db, payload, _actor(user))
    await audit_after_commit(
        db, user_id=user.get("sub"), action="update", module="payroll-settings",
        entity_id="settings", request=request,
        new_value={"cycle": payload.cycle, "cutoff": payload.cutoff, "payday": payload.payday},
    )
    return SuccessResponse(data=result)


@router.get("/components", response_model=SuccessResponse[list[ComponentOut]])
async def get_components(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await service.list_components(db))


@router.patch("/components/{code}", response_model=SuccessResponse[ComponentOut])
async def patch_component(
    code: str, payload: ComponentPatchIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    result = await service.update_component_rate(db, code, payload.default_rate)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="update", module="payroll-component",
        entity_id=code, request=request, new_value={"default_rate": payload.default_rate},
    )
    return SuccessResponse(data=result)


@router.get("/contracts", response_model=SuccessResponse[list[ContractSummaryOut]])
async def list_contracts(
    person_type: PersonType, db: AsyncSession = Depends(get_db), _: dict = Depends(READ),
):
    return SuccessResponse(data=await service.list_contract_summaries(db, person_type))


async def _contract_access(
    db: AsyncSession, user: dict, person_type: str, person_id: uuid.UUID,
) -> tuple[bool, bool]:
    """Returns (may_read, may_see_full_bank). Raises 403 if neither
    payroll.read nor self (contract §Permissions).
    """
    actor = _actor_required(user)
    is_reader = await service.has_permission(db, actor, "payroll.read")
    is_self = await service.is_self(db, actor, person_type, person_id)
    if not is_reader and not is_self:
        raise AppException(code="FORBIDDEN", message="Akses ditolak", status_code=403)
    show_bank = is_self or await service.has_permission(db, actor, "payroll.bank.read")
    return is_reader or is_self, show_bank


@router.get("/contracts/{person_type}/{person_id}", response_model=SuccessResponse[ContractOut])
async def get_contract(
    person_type: PersonType, person_id: uuid.UUID,
    db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user),
):
    _, show_bank = await _contract_access(db, user, person_type, person_id)
    return SuccessResponse(data=await service.get_contract(db, person_type, person_id, show_bank=show_bank))


@router.put("/contracts/{person_type}/{person_id}", response_model=SuccessResponse[ContractOut])
async def put_contract(
    person_type: PersonType, person_id: uuid.UUID, payload: ContractIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    actor = _actor_required(user)
    show_bank = await service.is_self(db, actor, person_type, person_id) or await service.has_permission(
        db, actor, "payroll.bank.read",
    )
    result = await service.update_contract(db, person_type, person_id, payload, actor, show_bank=show_bank)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="update", module="payroll-contract",
        entity_id=str(person_id), request=request,
        new_value={
            "person_type": person_type, "kind": payload.kind,
            "component_codes": [c.code for c in payload.components],
        },
    )
    return SuccessResponse(data=result)


# ═══════════════════════════════════════════════════════════════════════════
# Honor Tahap 2 — payroll periods (kontrak honor-tahap2.md §API)
# ═══════════════════════════════════════════════════════════════════════════


async def _period_access(db: AsyncSession, user: dict, person_type: str, person_id: uuid.UUID, run) -> bool:
    actor = _actor_required(user)
    may_read, show_bank = await period_service.person_access(db, actor, person_type, person_id, run)
    if not may_read:
        raise AppException(code="FORBIDDEN", message="Akses ditolak", status_code=403)
    return show_bank


@router.get("/periods/current", response_model=SuccessResponse[PeriodOut2])
async def get_current_period(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    start = await period_service.current_period_start(db)
    return SuccessResponse(data=await period_service.get_period(db, start))


@router.get("/periods", response_model=SuccessResponse[list[PeriodListRowOut]])
async def list_periods(
    limit: int = Query(default=12, ge=1, le=60), db: AsyncSession = Depends(get_db), _: dict = Depends(READ),
):
    return SuccessResponse(data=await period_service.list_periods(db, limit))


@router.get("/periods/{period_start}", response_model=SuccessResponse[PeriodOut2])
async def get_period(
    period_start: date, db: AsyncSession = Depends(get_db), _: dict = Depends(READ),
):
    return SuccessResponse(data=await period_service.get_period(db, period_start))


@router.get(
    "/periods/{period_start}/people/{person_type}/{person_id}", response_model=SuccessResponse[PersonDetailOut],
)
async def get_period_person(
    period_start: date, person_type: PersonType, person_id: uuid.UUID,
    db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user),
):
    run = await period_service.get_or_create_run(db, period_start)
    show_bank = await _period_access(db, user, person_type, person_id, run)
    return SuccessResponse(
        data=await period_service.get_person_detail(db, period_start, person_type, person_id, show_bank=show_bank),
    )


@router.post(
    "/periods/{period_start}/people/{person_type}/{person_id}/manual-lines",
    response_model=SuccessResponse[ManualLineOut],
)
async def add_manual_line(
    period_start: date, person_type: PersonType, person_id: uuid.UUID, payload: ManualLineIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    actor = _actor_required(user)
    run = await period_service.get_or_create_run(db, period_start)
    line = await period_service.add_manual_line(db, run, person_type, person_id, payload, actor)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="create", module="payroll-manual-line",
        entity_id=str(line.id), request=request,
        new_value={"period_start": period_start.isoformat(), "person_type": person_type, "kind": payload.kind},
    )
    return SuccessResponse(data=ManualLineOut(
        id=line.id, kind=line.kind, code=line.code, qty=line.qty, base_amount=line.base_amount,
        amount=line.amount, note=line.note, calc=period_service._manual_calc_text(
            line, await service._component_catalog(db),
        ),
        created_at=line.created_at,
    ))


@router.delete("/periods/{period_start}/people/{person_type}/{person_id}/manual-lines/{line_id}")
async def delete_manual_line(
    period_start: date, person_type: PersonType, person_id: uuid.UUID, line_id: uuid.UUID, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    run = await period_service.get_or_create_run(db, period_start)
    await period_service.delete_manual_line(db, run, person_type, person_id, line_id)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="delete", module="payroll-manual-line",
        entity_id=str(line_id), request=request,
        new_value={"period_start": period_start.isoformat(), "person_type": person_type},
    )
    return SuccessResponse(data=None)


@router.post("/periods/{period_start}/submit", response_model=SuccessResponse[PeriodOut2])
async def submit_period(
    period_start: date, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    actor = _actor_required(user)
    result = await period_service.submit_run(db, period_start, actor)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="submit", module="payroll-run",
        entity_id=period_start.isoformat(), request=request,
        new_value={"status": result["status"], "total": result["kpis"]["total"]},
    )
    return SuccessResponse(data=result)


@router.post("/periods/{period_start}/approve", response_model=SuccessResponse[PeriodOut2])
async def approve_period(
    period_start: date, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(APPROVE),
):
    actor = _actor_required(user)
    result = await period_service.approve_run(db, period_start, actor)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="approve", module="payroll-run",
        entity_id=period_start.isoformat(), request=request,
        new_value={"status": result["status"]},
    )
    return SuccessResponse(data=result)


@router.post("/periods/{period_start}/return", response_model=SuccessResponse[PeriodOut2])
async def return_period(
    period_start: date, payload: ReturnRunIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(APPROVE),
):
    actor = _actor_required(user)
    result = await period_service.return_run(db, period_start, payload.note, actor)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="return", module="payroll-run",
        entity_id=period_start.isoformat(), request=request,
        new_value={"status": result["status"], "note": payload.note},
    )
    return SuccessResponse(data=result)


@router.post(
    "/periods/{period_start}/corrections/{correction_id}/accept",
    response_model=SuccessResponse[CorrectionOut],
)
async def accept_correction(
    period_start: date, correction_id: uuid.UUID, payload: CorrectionAcceptIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    actor = _actor_required(user)
    run = await period_service.get_or_create_run(db, period_start)
    result = await period_service.accept_correction(
        db, run, correction_id, payload.note, payload.line, actor,
    )
    await audit_after_commit(
        db, user_id=user.get("sub"), action="accept", module="payroll-correction",
        entity_id=str(correction_id), request=request,
        new_value={"period_start": period_start.isoformat(), "line": bool(payload.line)},
    )
    return SuccessResponse(data=result)


@router.post(
    "/periods/{period_start}/corrections/{correction_id}/reject",
    response_model=SuccessResponse[CorrectionOut],
)
async def reject_correction(
    period_start: date, correction_id: uuid.UUID, payload: CorrectionRejectIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    actor = _actor_required(user)
    run = await period_service.get_or_create_run(db, period_start)
    result = await period_service.reject_correction(db, run, correction_id, payload.note, actor)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="reject", module="payroll-correction",
        entity_id=str(correction_id), request=request,
        new_value={"period_start": period_start.isoformat(), "note": payload.note},
    )
    return SuccessResponse(data=result)


@router.get("/periods/{period_start}/people/{person_type}/{person_id}/slip.pdf")
async def get_slip_pdf(
    period_start: date, person_type: PersonType, person_id: uuid.UUID,
    db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user),
):
    run = await period_service.get_or_create_run(db, period_start)
    is_draft = run.status == "draf"
    actor = _actor_required(user)
    is_reader = await service.has_permission(db, actor, "payroll.read")
    self_ = await service.is_self(db, actor, person_type, person_id)
    if is_draft and not is_reader:
        raise AppException(code="FORBIDDEN", message="Slip hanya bisa dilihat Admin saat masih draf.", status_code=403)
    if not is_draft and not is_reader and not (self_ and run.status == "disetujui"):
        raise AppException(code="FORBIDDEN", message="Akses ditolak", status_code=403)

    detail = await period_service.get_person_detail(
        db, period_start, person_type, person_id, show_bank=False,
    )
    pdf_bytes = _render_slip_pdf(run, detail, is_draft)
    return _pdf_response(pdf_bytes, period_start)


# ═══════════════════════════════════════════════════════════════════════════
# Honor Tahap 3 — self honor, GET /payroll/me* (kontrak honor-tahap3.md §Who/access)
# ═══════════════════════════════════════════════════════════════════════════


def _render_slip_pdf(run, detail: dict, is_draft: bool) -> bytes:
    return render_payroll_slip_pdf(SlipPdfData(
        club_name=CLUB_NAME,
        period_label=f"{run.period_start.isoformat()} - {run.period_end.isoformat()}",
        payday=run.payday, name=detail["name"], role=detail["role"],
        lines=[
            SlipPdfLine(name=ln["name"], calc=ln["calc"], amount=ln["amount"])
            for ln in detail["lines"]
        ] + [
            SlipPdfLine(name=ml["note"], calc=ml["calc"], amount=ml["amount"])
            for ml in detail["manual_lines"]
        ],
        total=detail["total"], is_draft=is_draft,
    ))


def _pdf_response(pdf_bytes: bytes, period_start: date) -> Response:
    return Response(
        content=pdf_bytes, media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="slip-honor-{period_start.isoformat()}.pdf"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/me", response_model=SuccessResponse[MeOut])
async def get_my_honor(db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    actor = _actor_required(user)
    return SuccessResponse(data=await period_service.get_me(db, actor))


@router.get("/me/periods/{period_start}", response_model=SuccessResponse[MePeriodDetailOut])
async def get_my_honor_period(
    period_start: date, db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user),
):
    actor = _actor_required(user)
    return SuccessResponse(data=await period_service.get_me_period(db, actor, period_start))


@router.get("/me/periods/{period_start}/slip.pdf")
async def get_my_honor_slip_pdf(
    period_start: date, db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user),
):
    actor = _actor_required(user)
    person_type, person_id, run = await period_service.get_me_period_pdf_context(db, actor, period_start)
    detail = await period_service.get_person_detail(db, period_start, person_type, person_id, show_bank=True)
    pdf_bytes = _render_slip_pdf(run, detail, run.status == "draf")
    return _pdf_response(pdf_bytes, period_start)


@router.post(
    "/me/periods/{period_start}/corrections", response_model=SuccessResponse[CorrectionOut],
)
async def create_my_correction(
    period_start: date, payload: CorrectionIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user),
):
    actor = _actor_required(user)
    found = await period_service.find_self_person(db, actor)
    if found is None:
        raise AppException(
            code="PAYROLL_NOT_LINKED", message="Akun Anda belum ditautkan ke data coach/pegawai.", status_code=404,
        )
    person_type, person_id, _name, _role = found
    run = await period_service.get_or_create_run(db, period_start)
    result = await period_service.create_correction(db, run, person_type, person_id, payload, actor)
    await audit_after_commit(
        db, user_id=user.get("sub"), action="create", module="payroll-correction",
        entity_id=str(result["id"]), request=request,
        new_value={"period_start": period_start.isoformat(), "kind": payload.kind},
    )
    return SuccessResponse(data=result)
