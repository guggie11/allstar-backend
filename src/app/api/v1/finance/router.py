"""Keuangan Tahap 1 — Tarif (kontrak tarif.md), /api/v1/finance.

Only super-admin holds finance.read/finance.update today (contract §API:
"NOT coach/head-coach unless existing seed patterns say otherwise" — no
pattern says otherwise, so this stays super-admin only, same as audit.read
and settings.manage).
"""
import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.api.v1.finance import service
from app.core.audit import audit_after_commit
from app.schemas.common import SuccessResponse
from app.schemas.finance import (
    CancelResultOut,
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
