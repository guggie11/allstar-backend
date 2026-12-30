"""Sesi latihan (4.4) + Dashboard coach (4.1), Tahap 1, /api/v1/sessions."""
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.api.v1.sessions import service
from app.core.audit import audit_after_commit
from app.schemas.common import SuccessResponse
from app.schemas.session import (
    CancelIn,
    CheckinIn,
    DashboardOut,
    IzinIn,
    NoteIn,
    RemindOut,
    ScoresIn,
    SessionDetailOut,
    SessionWeekOut,
)

router = APIRouter(prefix="/sessions", tags=["sessions"])

READ = require_permission("sessions.read")
UPDATE = require_permission("sessions.update")
MANAGE = require_permission("sessions.manage")


def _actor(user: dict) -> uuid.UUID:
    return uuid.UUID(str(user.get("sub")))


async def _audit(db, request, user, action, entity_id, **values) -> None:
    out = dict(values)
    for key in ("reason", "note", "incident_note", "izin_reason"):
        if key in out:
            value = out.pop(key)
            out[f"{key}_length"] = len(value) if value else None
    await audit_after_commit(
        db, user_id=user.get("sub"), action=action, module="sessions",
        entity_id=str(entity_id), request=request, new_value=out,
    )


@router.get("", response_model=SuccessResponse[SessionWeekOut])
async def week(
    week: date = Query(...),
    mine: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(READ),
):
    monday = service.monday_of(week)
    items = await service.week_list(db, _actor(user), monday, mine)
    return SuccessResponse(data={"week_start": monday, "items": items})


@router.get("/dashboard", response_model=SuccessResponse[DashboardOut])
async def dashboard(db: AsyncSession = Depends(get_db), user: dict = Depends(READ)):
    return SuccessResponse(data=await service.coach_dashboard(db, _actor(user)))


@router.get("/{session_id}", response_model=SuccessResponse[SessionDetailOut])
async def detail(session_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: dict = Depends(READ)):
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/athletes/{athlete_id}/checkin", response_model=SuccessResponse[SessionDetailOut])
async def checkin(
    session_id: uuid.UUID, athlete_id: uuid.UUID, payload: CheckinIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    await service.checkin(db, session_id, athlete_id, _actor(user), payload.status)
    await _audit(db, request, user, "checkin", session_id, athlete_id=str(athlete_id), status=payload.status)
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/athletes/{athlete_id}/checkin/undo", response_model=SuccessResponse[SessionDetailOut])
async def undo_checkin(
    session_id: uuid.UUID, athlete_id: uuid.UUID, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    await service.undo_checkin(db, session_id, athlete_id, _actor(user))
    await _audit(db, request, user, "undo_checkin", session_id, athlete_id=str(athlete_id))
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/athletes/{athlete_id}/izin", response_model=SuccessResponse[SessionDetailOut])
async def izin(
    session_id: uuid.UUID, athlete_id: uuid.UUID, payload: IzinIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    await service.mark_izin(db, session_id, athlete_id, _actor(user), payload.reason)
    await _audit(db, request, user, "izin", session_id, athlete_id=str(athlete_id), reason=payload.reason)
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/athletes/{athlete_id}/scores", response_model=SuccessResponse[SessionDetailOut])
async def scores(
    session_id: uuid.UUID, athlete_id: uuid.UUID, payload: ScoresIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    await service.upsert_scores(db, session_id, athlete_id, _actor(user), payload.scores)
    await _audit(
        db, request, user, "score", session_id, athlete_id=str(athlete_id), material_count=len(payload.scores),
    )
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/coach/checkin", response_model=SuccessResponse[SessionDetailOut])
async def coach_checkin(
    session_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    await service.coach_checkin(db, session_id, _actor(user))
    await _audit(db, request, user, "coach_checkin", session_id)
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/coach/checkout", response_model=SuccessResponse[SessionDetailOut])
async def coach_checkout(
    session_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    await service.coach_checkout(db, session_id, _actor(user))
    await _audit(db, request, user, "coach_checkout", session_id)
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/coach/undo", response_model=SuccessResponse[SessionDetailOut])
async def coach_undo(
    session_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    await service.coach_undo(db, session_id, _actor(user))
    await _audit(db, request, user, "coach_undo", session_id)
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.patch("/{session_id}/note", response_model=SuccessResponse[SessionDetailOut])
async def note(
    session_id: uuid.UUID, payload: NoteIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    await service.set_note(db, session_id, _actor(user), payload.note, payload.incident, payload.incident_note)
    await _audit(
        db, request, user, "note", session_id, note=payload.note, incident=payload.incident,
        incident_note=payload.incident_note,
    )
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/send", response_model=SuccessResponse[SessionDetailOut])
async def send(session_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE)):
    await service.send(db, session_id, _actor(user))
    await _audit(db, request, user, "send", session_id)
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/diliburkan", response_model=SuccessResponse[SessionDetailOut])
async def diliburkan(
    session_id: uuid.UUID, payload: CancelIn, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(MANAGE),
):
    await service.cancel_session(db, session_id, _actor(user), payload.reason)
    await _audit(db, request, user, "diliburkan", session_id, reason=payload.reason)
    return SuccessResponse(data=await service.get_detail(db, session_id, _actor(user)))


@router.post("/{session_id}/remind", response_model=SuccessResponse[RemindOut])
async def remind(
    session_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE),
):
    sent = await service.remind(db, session_id, _actor(user))
    await _audit(db, request, user, "remind", session_id, sent=sent)
    return SuccessResponse(data={"sent": sent})
