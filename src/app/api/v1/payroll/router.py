"""Honor Tahap 1 (kontrak honor-tahap1.md), /api/v1/payroll.

Reads are either `payroll.read` (everyone) or self (a coach/staff member
viewing their own contract, without payroll.read); writes always need
`payroll.update`. Bank numbers are masked unless the caller holds
`payroll.bank.read` or is viewing their own contract (contract
§Permissions).
"""
import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_permission
from app.api.v1.payroll import service
from app.core.audit import audit_after_commit
from app.core.exceptions import AppException
from app.schemas.common import SuccessResponse
from app.schemas.payroll import (
    ComponentOut,
    ComponentPatchIn,
    ContractIn,
    ContractOut,
    ContractSummaryOut,
    PersonType,
    SettingsIn,
    SettingsOut,
)

router = APIRouter(prefix="/payroll", tags=["payroll"])

READ = require_permission("payroll.read")
UPDATE = require_permission("payroll.update")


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
