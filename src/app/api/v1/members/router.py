"""Anggota API (Kelas + Anggota Tahap 1), /api/v1/members."""
import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.api.v1.members import service
from app.core.audit import audit_after_commit
from app.schemas.common import SuccessResponse
from app.schemas.members import (
    BulkMoveIn,
    BulkMoveOut,
    MemberDetailOut,
    MemberListOut,
    MemberMoveIn,
    MemberStatusIn,
    MemberSummaryOut,
)

router = APIRouter(prefix="/members", tags=["members"])

READ = require_permission("members.read")
UPDATE = require_permission("members.update")


def _actor(user: dict) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(user.get("sub")))
    except (ValueError, TypeError):
        return None


async def _audit(db, request, user, action, entity_id, **values):
    await audit_after_commit(
        db, user_id=user.get("sub"), action=action, module="members",
        entity_id=str(entity_id), request=request, **values,
    )


def _redact_reason(values: dict) -> dict:
    """Audit without free text (contract): only the reason's length, never
    the raw "reason" key — present or absent, always normalized the same
    way (e.g. activating without a reason used to leave "reason": null
    instead of a reason_length, inconsistent with cuti/nonaktif)."""
    out = dict(values)
    if "reason" in out:
        reason = out.pop("reason")
        out["reason_length"] = len(reason) if reason else None
    return out


@router.get("", response_model=SuccessResponse[MemberListOut])
async def list_members(
    status: str | None = None,
    level_id: uuid.UUID | None = None,
    program_id: uuid.UUID | None = None,
    coach_id: uuid.UUID | None = None,
    search: str | None = None,
    #: no_level|no_program|over_capacity|cuti|any (union of the four),
    #: overrides status= if both are given; see MemberIssue's docstring.
    issue: str | None = None,
    sort: str = "name",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(READ),
):
    data = await service.list_members(
        db, status=status, level_id=level_id, program_id=program_id, coach_id=coach_id,
        search=search, issue=issue, sort=sort, page=page, page_size=page_size,
    )
    return SuccessResponse(data=data)


@router.get("/summary", response_model=SuccessResponse[MemberSummaryOut])
async def summary(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await service.summary(db))


@router.get("/{athlete_id}", response_model=SuccessResponse[MemberDetailOut])
async def get_member(
    athlete_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(READ)
):
    return SuccessResponse(data=await service.get_detail(db, athlete_id))


@router.patch("/{athlete_id}/move", response_model=SuccessResponse[MemberDetailOut])
async def move_member(
    athlete_id: uuid.UUID,
    payload: MemberMoveIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    before = await service.move(db, athlete_id, payload, _actor(user))
    sent = payload.model_dump(exclude_unset=True, mode="json")
    # `before` holds raw uuid.UUID values; old_value must be JSON-serializable
    # too, or audit_after_commit's INSERT fails and is silently swallowed —
    # that is why only status changes used to reach audit_logs (bug B).
    before_json = {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in before.items()}
    await _audit(
        db, request, user, "move", athlete_id,
        old_value=_redact_reason({k: v for k, v in before_json.items() if k in sent}),
        new_value=_redact_reason(sent),
    )
    return SuccessResponse(data=await service.get_detail(db, athlete_id))


@router.post("/{athlete_id}/status", response_model=SuccessResponse[MemberDetailOut])
async def change_member_status(
    athlete_id: uuid.UUID,
    payload: MemberStatusIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    before = await service.change_status(db, athlete_id, payload, _actor(user))
    await _audit(
        db, request, user, "status", athlete_id,
        old_value={"status": before},
        new_value=_redact_reason({"status": payload.status, "reason": payload.reason}),
    )
    return SuccessResponse(data=await service.get_detail(db, athlete_id))


@router.post("/bulk-move", response_model=SuccessResponse[BulkMoveOut])
async def bulk_move_members(
    payload: BulkMoveIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    result = await service.bulk_move(db, payload, _actor(user))
    await _audit(
        db, request, user, "bulk-move", "program:" + str(payload.program_id),
        new_value={"athlete_count": len(payload.athlete_ids), "moved": result["moved"]},
    )
    return SuccessResponse(data=result)
