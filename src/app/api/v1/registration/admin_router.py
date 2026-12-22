"""/api/v1/admin/registrations — Tahap A of the club's side of registration.

Reviewing, scheduling a trial session, attendance, and rejection. Unlike
app.api.v1.registration.router (the parent's own view), every endpoint here
is gated by the `registration.review` permission, not by ownership.

Tahap B (asesmen, penempatan & keputusan, laporan) design decisions:

- POST /{id}/report twice (already published) and POST /{id}/report before
  a decision exists both return 409, with distinct codes:
  REPORT_ALREADY_PUBLISHED (idempotency guard) vs REGISTRATION_STAGE_INVALID
  (nothing to publish yet). Neither is in the contract by name; these are
  the ones this backend ships and tests against.
- `placement` on GET /{id} is present as soon as an assessment exists
  (stage "keputusan" onward), not only once a decision is saved: decision,
  level, reason, note, first_session and class_schedule start out null and
  fill in once POST /{id}/decision runs. This lets the FE render the
  "Penempatan & keputusan" panel's static parts before the admin decides.
- `placement.options` is the step 4 "preview per level" (Jadwal kelas /
  Latihan pertama shown under the level radiogroup before saving): one
  entry per ACTIVE class level, in order, computed with the same
  class_schedule_text / first-session helpers used by POST /{id}/decision.
  It stays populated (harmlessly) after a decision is saved too — the FE
  only needs options before saving, but there is no reason to blank it out
  afterwards, and keeping it avoids a second branch for "did we decide yet".
"""
import logging
import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.api.v1.auth import email as email_service
from app.api.v1.registration import service
from app.core.audit import audit_after_commit
from app.schemas.common import SuccessResponse
from app.schemas.registration import (
    AdminRegistrationDetail,
    AdminRegistrationList,
    AssessmentIn,
    AssessmentMaterialOut,
    AttendanceIn,
    CapacityIn,
    ChecksIn,
    CoachOut,
    DecisionIn,
    LevelOut,
    RejectIn,
    ReportCalledIn,
    ScheduleIn,
    TrialContactIn,
    TrialSessionCreate,
    TrialSlotItem,
    VenueOut,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/registrations", tags=["admin-registrations"])

REVIEW = require_permission("registration.review")


def _actor_id(user: dict) -> uuid.UUID | None:
    try:
        return uuid.UUID(user["sub"])
    except (KeyError, ValueError, TypeError):
        return None


async def _audit(db, request, user, action, entity_id, **values):
    await audit_after_commit(
        db, user_id=user.get("sub"), action=action, module="registration",
        entity_id=str(entity_id), request=request, **values,
    )


@router.get("/", response_model=SuccessResponse[AdminRegistrationList])
async def list_registrations(
    stage: str = Query("semua"),
    q: str | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(REVIEW),
):
    data = await service.list_admin_registrations(db, stage, q, page, per_page)
    return SuccessResponse(data=data, message="OK")


@router.get("/coaches", response_model=SuccessResponse[list[CoachOut]])
async def coaches(db: AsyncSession = Depends(get_db), _: dict = Depends(REVIEW)):
    """Active coaches for the schedule dropdown."""
    return SuccessResponse(data=await service.list_coaches(db), message="OK")


@router.get("/venues", response_model=SuccessResponse[list[VenueOut]])
async def venues(db: AsyncSession = Depends(get_db), _: dict = Depends(REVIEW)):
    """Active venues for the 'Tambah slot' dropdown (pendaftaran-slot-khusus.md)."""
    return SuccessResponse(data=await service.list_venues(db), message="OK")


@router.get("/assessment-materials", response_model=SuccessResponse[list[AssessmentMaterialOut]])
async def assessment_materials(db: AsyncSession = Depends(get_db), _: dict = Depends(REVIEW)):
    """Active Teknik/Trik materials, for the asesmen rubric (Tahap B)."""
    return SuccessResponse(data=await service.list_assessment_materials(db), message="OK")


@router.get("/levels", response_model=SuccessResponse[list[LevelOut]])
async def levels(db: AsyncSession = Depends(get_db), _: dict = Depends(REVIEW)):
    """Active class levels, for the Level awal radiogroup (Tahap B)."""
    return SuccessResponse(data=await service.list_levels(db), message="OK")


@router.post("/trial-sessions", response_model=SuccessResponse[TrialSlotItem], status_code=201)
async def create_trial_session(
    body: TrialSessionCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    item = await service.create_trial_session(db, body, _actor_id(user))
    await _audit(
        db, request, user, "create_trial_session", item.trial_session_id,
        new_value={"date": str(body.date), "start": body.start.isoformat(), "end": body.end.isoformat(),
                   "venue_id": str(body.venue_id), "capacity": body.capacity},
    )
    return SuccessResponse(data=item, message="Slot khusus dibuat")


@router.delete("/trial-sessions/{session_id}", response_model=SuccessResponse[None])
async def delete_trial_session(
    session_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.delete_trial_session(db, session_id)
    await _audit(db, request, user, "delete_trial_session", session_id)
    return SuccessResponse(data=None, message="Slot khusus dihapus")


@router.get("/trial-slots", response_model=SuccessResponse[list[TrialSlotItem]])
async def trial_slots(
    athlete_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(REVIEW),
):
    return SuccessResponse(data=await service.list_trial_slots(db, athlete_id), message="OK")


@router.put("/trial-slots/capacity", response_model=SuccessResponse[TrialSlotItem])
async def set_capacity(
    body: CapacityIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    slot = await service.set_trial_capacity(db, body)
    entity_id = str(body.trial_session_id) if body.trial_session_id else f"{body.program_slot_id}:{body.date}"
    new_value = {"capacity": body.capacity}
    if body.trial_session_id:
        new_value["trial_session_id"] = str(body.trial_session_id)
    else:
        new_value.update({"program_slot_id": str(body.program_slot_id), "date": str(body.date)})
    await _audit(db, request, user, "capacity", entity_id, new_value=new_value)
    return SuccessResponse(data=slot, message="Kapasitas sesi coba disimpan")


@router.get("/{athlete_id}", response_model=SuccessResponse[AdminRegistrationDetail])
async def detail(athlete_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(REVIEW)):
    return SuccessResponse(data=await service.get_admin_detail(db, athlete_id), message="OK")


@router.delete("/families/{owner_id}/members/{user_id}", response_model=SuccessResponse[None])
async def revoke_family_member(
    owner_id: uuid.UUID, user_id: uuid.UUID, request: Request,
    db: AsyncSession = Depends(get_db), user: dict = Depends(REVIEW),
):
    relation = await service.revoke_family_member(db, owner_id, user_id)
    await _audit(
        db, request, user, "revoke_family_member", user_id,
        new_value={"relation": relation, "owner_id": str(owner_id)},
    )
    return SuccessResponse(data=None, message="Akses dicabut")


@router.put("/{athlete_id}/checks", response_model=SuccessResponse[AdminRegistrationDetail])
async def update_checks(
    athlete_id: uuid.UUID,
    body: ChecksIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.update_checks(db, athlete_id, body)
    await _audit(db, request, user, "check", athlete_id, new_value=body.model_dump())
    return SuccessResponse(data=await service.get_admin_detail(db, athlete_id), message="Cek data disimpan")


@router.post("/{athlete_id}/schedule", response_model=SuccessResponse[AdminRegistrationDetail])
async def schedule(
    athlete_id: uuid.UUID,
    body: ScheduleIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.schedule_trial(db, athlete_id, body)
    new_value = {"coach_id": str(body.coach_id), "contacted": body.contacted}
    if body.trial_session_id:
        new_value["trial_session_id"] = str(body.trial_session_id)
    else:
        new_value.update({"program_slot_id": str(body.program_slot_id), "date": str(body.date)})
    await _audit(db, request, user, "schedule", athlete_id, new_value=new_value)
    detail_out = await service.get_admin_detail(db, athlete_id)
    try:
        await email_service.send_trial_scheduled_email(detail_out)
    except Exception:  # noqa: BLE001
        logger.warning("trial schedule email for athlete %s not sent", athlete_id, exc_info=True)
    return SuccessResponse(data=detail_out, message="Jadwal sesi coba disimpan")


@router.patch("/{athlete_id}/trial", response_model=SuccessResponse[AdminRegistrationDetail])
async def mark_contacted(
    athlete_id: uuid.UUID,
    body: TrialContactIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.mark_contacted(db, athlete_id, body)
    await _audit(db, request, user, "contact", athlete_id, new_value={"contacted": body.contacted})
    return SuccessResponse(data=await service.get_admin_detail(db, athlete_id), message="Data disimpan")


@router.post("/{athlete_id}/attendance", response_model=SuccessResponse[AdminRegistrationDetail])
async def attendance(
    athlete_id: uuid.UUID,
    body: AttendanceIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.record_attendance(db, athlete_id, body)
    await _audit(db, request, user, "attendance", athlete_id, new_value={"attended": body.attended})
    return SuccessResponse(data=await service.get_admin_detail(db, athlete_id), message="Kehadiran dicatat")


@router.post("/{athlete_id}/reject", response_model=SuccessResponse[AdminRegistrationDetail])
async def reject(
    athlete_id: uuid.UUID,
    body: RejectIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.reject_registration(db, athlete_id, body, _actor_id(user))
    await _audit(
        db, request, user, "reject", athlete_id,
        new_value={"reason": body.reason, "note": body.note},
    )
    detail_out = await service.get_admin_detail(db, athlete_id)
    try:
        await email_service.send_registration_declined_email(detail_out)
    except Exception:  # noqa: BLE001
        logger.warning("rejection email for athlete %s not sent", athlete_id, exc_info=True)
    return SuccessResponse(data=detail_out, message="Pendaftaran ditolak")


@router.put("/{athlete_id}/assessment", response_model=SuccessResponse[AdminRegistrationDetail])
async def save_assessment(
    athlete_id: uuid.UUID,
    body: AssessmentIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.upsert_assessment(db, athlete_id, body, _actor_id(user))
    # Audit has no note text (contract §Tests): only the shape of what was saved.
    await _audit(
        db, request, user, "assessment", athlete_id,
        new_value={"material_count": len(body.scores), "gear_safe": body.gear_safe},
    )
    return SuccessResponse(data=await service.get_admin_detail(db, athlete_id), message="Asesmen disimpan")


@router.post("/{athlete_id}/decision", response_model=SuccessResponse[AdminRegistrationDetail])
async def decision(
    athlete_id: uuid.UUID,
    body: DecisionIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.save_decision(db, athlete_id, body, _actor_id(user))
    await _audit(
        db, request, user, "decision", athlete_id,
        new_value={"decision": body.decision, "level_id": str(body.level_id) if body.level_id else None,
                   "reason": body.reason},
    )
    return SuccessResponse(data=await service.get_admin_detail(db, athlete_id), message="Keputusan disimpan")


@router.post("/{athlete_id}/report", response_model=SuccessResponse[AdminRegistrationDetail])
async def publish_report(
    athlete_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.publish_report(db, athlete_id)
    await _audit(db, request, user, "publish_report", athlete_id, new_value={})
    return SuccessResponse(data=await service.get_admin_detail(db, athlete_id), message="Laporan tampil di akun orang tua")


@router.patch("/{athlete_id}/report", response_model=SuccessResponse[AdminRegistrationDetail])
async def report_called(
    athlete_id: uuid.UUID,
    body: ReportCalledIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(REVIEW),
):
    await service.set_report_called(db, athlete_id, body)
    await _audit(db, request, user, "report_called", athlete_id, new_value={"called": body.called})
    return SuccessResponse(data=await service.get_admin_detail(db, athlete_id), message="Data disimpan")
