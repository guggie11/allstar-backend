"""Training reference data API (PRD v1.4, F-31)."""
import logging
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.api.v1.auth.email import send_invitation_email
from app.api.v1.training import coaches, plans, service, staff
from app.core.audit import audit_after_commit
from app.core.config import settings
from app.core.exceptions import AppException
from app.models.training import ClassLevel, Program, TrainingDiscipline, TrainingTier, Venue
from app.models.user import User
from app.schemas.common import SuccessResponse
from app.schemas.training import (
    CertificationCreate,
    ClassLevelCreate,
    ClassLevelResponse,
    ClassLevelUpdate,
    CoachCreate,
    CoachCreated,
    CoachProfileResponse,
    CoachRef,
    CoachUpdate,
    ColoredCreate,
    ColoredResponse,
    ColoredUpdate,
    PlanCreate,
    PlanOut,
    PlanSave,
    PlanSummary,
    ProgramCreate,
    ProgramResponse,
    ProgramUpdate,
    PublicOrder,
    SlotSession,
    StaffCreate,
    StaffDocumentCreate,
    StaffResponse,
    StaffUpdate,
    VenueCreate,
    VenueResponse,
    VenueUpdate,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/training", tags=["training"])

READ = require_permission("training.read")
CREATE = require_permission("training.create")
UPDATE = require_permission("training.update")
DELETE = require_permission("training.delete")


async def _audit(db, request, user, action, module, entity_id, refresh=(), **values):
    await audit_after_commit(
        db,
        user_id=user.get("sub"),
        action=action,
        module=f"training-{module}",
        entity_id=str(entity_id),
        request=request,
        refresh=refresh,
        **values,
    )


#: Fields whose content never belongs in the audit trail — only that they changed.
_REDACTED_AUDIT_FIELDS = ("phone", "note")


def _redact(values: dict) -> dict:
    return {k: (True if k in _REDACTED_AUDIT_FIELDS else v) for k, v in values.items()}


def _simple(path: str, model, response, create_schema, update_schema) -> None:
    """GET/POST/PATCH/DELETE for a plain reference table."""

    @router.get(f"/{path}", response_model=SuccessResponse[list[response]], name=f"list_{path}")
    async def _list(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
        return SuccessResponse(data=await service.list_rows(db, model))

    @router.post(
        f"/{path}",
        response_model=SuccessResponse[response],
        status_code=201,
        name=f"create_{path}",
    )
    async def _create(
        payload: create_schema,
        request: Request,
        db: AsyncSession = Depends(get_db),
        user: dict = Depends(CREATE),
    ):
        row = await service.create_row(db, model, payload)
        await _audit(db, request, user, "create", path, row.id, (row,))
        return SuccessResponse(data=row)

    @router.patch(
        f"/{path}/{{row_id}}", response_model=SuccessResponse[response], name=f"update_{path}"
    )
    async def _update(
        row_id: uuid.UUID,
        payload: update_schema,
        request: Request,
        db: AsyncSession = Depends(get_db),
        user: dict = Depends(UPDATE),
    ):
        row = await service.update_row(db, model, row_id, payload)
        await _audit(db, request, user, "update", path, row_id, (row,))
        return SuccessResponse(data=row)

    @router.delete(
        f"/{path}/{{row_id}}", response_model=SuccessResponse[dict], name=f"delete_{path}"
    )
    async def _delete(
        row_id: uuid.UUID,
        request: Request,
        db: AsyncSession = Depends(get_db),
        user: dict = Depends(DELETE),
    ):
        await service.delete_row(db, model, row_id)
        await _audit(db, request, user, "delete", path, row_id)
        return SuccessResponse(data={"deleted": True})


_simple("disciplines", TrainingDiscipline, ColoredResponse, ColoredCreate, ColoredUpdate)
_simple("tiers", TrainingTier, ColoredResponse, ColoredCreate, ColoredUpdate)
_simple("venues", Venue, VenueResponse, VenueCreate, VenueUpdate)


@router.get("/coaches", response_model=SuccessResponse[list[CoachRef]])
async def list_coaches(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    """Coach profiles (id = coach profile id) of accounts holding the Pelatih or Head Coach role."""
    return SuccessResponse(data=await service.list_coaches(db))


# ── Class levels ───────────────────────────────────────────────────────────


@router.get("/class-levels", response_model=SuccessResponse[list[ClassLevelResponse]])
async def list_levels(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    rows = await service.list_rows(db, ClassLevel)
    counts = await service.member_counts(db)
    ids = [r.id for r in rows]
    schedules = await service.level_program_schedules(db, ids)
    program_ids = await service.level_program_ids(db, ids)
    return SuccessResponse(
        data=[
            service.level_out(r, counts.get(r.id, 0), schedules.get(r.id, []), program_ids.get(r.id, []))
            for r in rows
        ]
    )


@router.post(
    "/class-levels", response_model=SuccessResponse[ClassLevelResponse], status_code=201
)
async def create_level(
    payload: ClassLevelCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(CREATE),
):
    row = await service.create_level(db, payload)
    await _audit(db, request, user, "create", "class-levels", row.id, (row,))
    program_ids = await service.level_program_ids(db, [row.id])
    return SuccessResponse(data=service.level_out(row, program_ids=program_ids.get(row.id, [])))


@router.patch("/class-levels/{row_id}", response_model=SuccessResponse[ClassLevelResponse])
async def update_level(
    row_id: uuid.UUID,
    payload: ClassLevelUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    row = await service.update_level(db, row_id, payload)
    await _audit(db, request, user, "update", "class-levels", row_id, (row,))
    counts = await service.member_counts(db, [row_id])
    schedules = await service.level_program_schedules(db, [row_id])
    program_ids = await service.level_program_ids(db, [row_id])
    return SuccessResponse(
        data=service.level_out(
            row, counts.get(row_id, 0), schedules.get(row_id, []), program_ids.get(row_id, [])
        )
    )


@router.delete("/class-levels/{row_id}", response_model=SuccessResponse[dict])
async def delete_level(
    row_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(DELETE),
):
    await service.delete_row(db, ClassLevel, row_id)
    await _audit(db, request, user, "delete", "class-levels", row_id)
    return SuccessResponse(data={"deleted": True})


# ── Programs ───────────────────────────────────────────────────────────────


@router.get("/programs", response_model=SuccessResponse[list[ProgramResponse]])
async def list_programs(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    rows = await service.list_rows(db, Program)
    return SuccessResponse(data=[service.program_out(r) for r in rows])


@router.post("/programs", response_model=SuccessResponse[ProgramResponse], status_code=201)
async def create_program(
    payload: ProgramCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(CREATE),
):
    row = await service.create_program(db, payload)
    await _audit(db, request, user, "create", "programs", row.id, (row,))
    return SuccessResponse(data=service.program_out(row))


@router.patch("/programs/{row_id}", response_model=SuccessResponse[ProgramResponse])
async def update_program(
    row_id: uuid.UUID,
    payload: ProgramUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    row = await service.update_program(db, row_id, payload)
    await _audit(db, request, user, "update", "programs", row_id, (row,))
    return SuccessResponse(data=service.program_out(row))


@router.delete("/programs/{row_id}", response_model=SuccessResponse[dict])
async def delete_program(
    row_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(DELETE),
):
    await service.delete_program(db, row_id)
    await _audit(db, request, user, "delete", "programs", row_id)
    return SuccessResponse(data={"deleted": True})


# ── Coaches (design v3, board 10) ──────────────────────────────────────────


@router.get("/coach-profiles", response_model=SuccessResponse[list[CoachProfileResponse]])
async def list_coach_profiles(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await coaches.list_coaches(db))


@router.post("/coach-profiles", response_model=SuccessResponse[CoachCreated], status_code=201)
async def create_coach_profile(
    payload: CoachCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(CREATE),
):
    actor = await db.get(User, _actor(user))
    coach_id, token, linked = await coaches.create(db, payload, actor.name if actor else None)
    coach = await coaches.read(db, coach_id)
    # Who was made a coach, and whether an account that already existed was linked.
    await _audit(
        db, request, user, "create", "coaches", coach_id,
        new_value={"email": coach["email"], "position": coach["position"],
                   "account": "linked" if linked else "invited"},
    )
    invite_sent, invite_link = True, None
    if token is not None:
        try:
            await send_invitation_email(coach["email"], token)
        except Exception:  # noqa: BLE001 - mail failure must not undo the coach
            logger.warning("coach invitation email to %s not sent", coach["email"], exc_info=True)
            invite_sent = False
            invite_link = f"{settings.FRONTEND_URL}/accept-invitation?token={token}"
    return SuccessResponse(
        data={"coach": coach, "invite_sent": invite_sent, "invite_link": invite_link}
    )


@router.patch("/coach-profiles/{coach_id}", response_model=SuccessResponse[CoachProfileResponse])
async def update_coach_profile(
    coach_id: uuid.UUID,
    payload: CoachUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    before = await coaches.update_coach(db, coach_id, payload, _actor(user))
    sent = payload.model_dump(exclude_unset=True, mode="json")
    await _audit(
        db, request, user, "update", "coaches", coach_id,
        old_value=_redact({k: v for k, v in before.items() if k in sent}), new_value=_redact(sent),
    )
    return SuccessResponse(data=await coaches.read(db, coach_id))


@router.delete("/coach-profiles/{coach_id}", response_model=SuccessResponse[dict])
async def delete_coach_profile(
    coach_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(DELETE),
):
    await coaches.delete_coach(db, coach_id, _actor(user))
    await _audit(db, request, user, "delete", "coaches", coach_id)
    return SuccessResponse(data={"deleted": True})


@router.post(
    "/coach-profiles/{coach_id}/certifications",
    response_model=SuccessResponse[CoachProfileResponse],
    status_code=201,
)
async def add_coach_certification(
    coach_id: uuid.UUID,
    payload: CertificationCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    await coaches.add_certification(db, coach_id, payload)
    await _audit(db, request, user, "update", "coaches", coach_id)
    return SuccessResponse(data=await coaches.read(db, coach_id))


@router.delete(
    "/coach-profiles/{coach_id}/certifications/{cert_id}",
    response_model=SuccessResponse[CoachProfileResponse],
)
async def delete_coach_certification(
    coach_id: uuid.UUID,
    cert_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    await coaches.delete_certification(db, coach_id, cert_id)
    await _audit(db, request, user, "update", "coaches", coach_id)
    return SuccessResponse(data=await coaches.read(db, coach_id))


@router.put("/coach-profiles/public-order", response_model=SuccessResponse[list[CoachProfileResponse]])
async def set_coach_public_order(
    payload: PublicOrder,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    """Order of the coaches shown on the landing page, all at once."""
    await coaches.set_public_order(db, payload.coach_ids)
    await _audit(db, request, user, "update", "coaches", "public-order")
    return SuccessResponse(data=await coaches.list_coaches(db))


def _actor(user: dict) -> uuid.UUID:
    """The caller's id. Fails closed: the self-edit guards depend on it."""
    try:
        return uuid.UUID(str(user.get("sub")))
    except ValueError:
        raise AppException(code="UNAUTHORIZED", message="Sesi tidak valid", status_code=401) from None


# ── Pegawai (design v6, board 5.4) ──────────────────────────────────────────


@router.get("/staff", response_model=SuccessResponse[list[StaffResponse]])
async def list_staff_members(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await staff.list_staff(db))


@router.post("/staff", response_model=SuccessResponse[StaffResponse], status_code=201)
async def create_staff_member(
    payload: StaffCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(CREATE),
):
    staff_id, token = await staff.create(db, payload)
    await _audit(db, request, user, "create", "staff", staff_id, new_value=_redact({"name": payload.name}))
    return SuccessResponse(data=await _staff_with_invite(db, staff_id, token))


@router.patch("/staff/{staff_id}", response_model=SuccessResponse[StaffResponse])
async def update_staff_member(
    staff_id: uuid.UUID,
    payload: StaffUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    changed, token = await staff.update_staff(db, staff_id, payload)
    await _audit(db, request, user, "update", "staff", staff_id, new_value=_redact(changed))
    return SuccessResponse(data=await _staff_with_invite(db, staff_id, token))


async def _staff_with_invite(db: AsyncSession, staff_id: uuid.UUID, token: str | None) -> dict:
    """Staff response, with invite_sent/invite_link filled in only when a
    brand-new account was just created for it (mirrors create_coach_profile)."""
    data = await staff.read(db, staff_id)
    if token is None:
        return data
    invite_sent, invite_link = True, None
    email = data["account"]["email"]
    try:
        await send_invitation_email(email, token)
    except Exception:  # noqa: BLE001 - mail failure must not undo the staff record
        logger.warning("staff invitation email to %s not sent", email, exc_info=True)
        invite_sent = False
        invite_link = f"{settings.FRONTEND_URL}/accept-invitation?token={token}"
    data["invite_sent"] = invite_sent
    data["invite_link"] = invite_link
    return data


@router.delete("/staff/{staff_id}", response_model=SuccessResponse[dict])
async def delete_staff_member(
    staff_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(DELETE),
):
    await staff.delete_staff(db, staff_id)
    await _audit(db, request, user, "delete", "staff", staff_id)
    return SuccessResponse(data={"deleted": True})


@router.post(
    "/staff/{staff_id}/documents", response_model=SuccessResponse[StaffResponse], status_code=201
)
async def add_staff_document(
    staff_id: uuid.UUID,
    payload: StaffDocumentCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    await staff.add_document(db, staff_id, payload)
    await _audit(db, request, user, "update", "staff", staff_id)
    return SuccessResponse(data=await staff.read(db, staff_id))


@router.delete(
    "/staff/{staff_id}/documents/{doc_id}", response_model=SuccessResponse[StaffResponse]
)
async def delete_staff_document(
    staff_id: uuid.UUID,
    doc_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    await staff.delete_document(db, staff_id, doc_id)
    await _audit(db, request, user, "update", "staff", staff_id)
    return SuccessResponse(data=await staff.read(db, staff_id))


# ── Pelatihan studio (F-33) ────────────────────────────────────────────────


@router.get("/plans", response_model=SuccessResponse[list[PlanSummary]])
async def list_plans(
    month: date | None = None, db: AsyncSession = Depends(get_db), _: dict = Depends(READ)
):
    return SuccessResponse(data=await plans.list_plans(db, month))


@router.get("/plans/preview", response_model=SuccessResponse[list[SlotSession]])
async def preview_plan(
    class_level_id: uuid.UUID,
    program_id: uuid.UUID,
    month: date,
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(READ),
):
    """The sessions a new plan would get, before it is created."""
    return SuccessResponse(data=await plans.preview(db, class_level_id, program_id, month))


@router.post("/plans", response_model=SuccessResponse[PlanOut], status_code=201)
async def create_plan(
    payload: PlanCreate, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(CREATE)
):
    plan_id = await plans.create_plan(db, payload, _actor(user))
    await _audit(db, request, user, "create", "plans", plan_id)
    return SuccessResponse(data=await plans.get_plan(db, plan_id))


@router.get("/plans/{plan_id}", response_model=SuccessResponse[PlanOut])
async def get_plan(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    return SuccessResponse(data=await plans.get_plan(db, plan_id))


@router.put("/plans/{plan_id}", response_model=SuccessResponse[PlanOut])
async def save_plan(
    plan_id: uuid.UUID,
    payload: PlanSave,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(UPDATE),
):
    """Autosave: the whole plan, sessions replaced."""
    await plans.save_plan(db, plan_id, payload, _actor(user))
    await _audit(db, request, user, "update", "plans", plan_id)
    return SuccessResponse(data=await plans.get_plan(db, plan_id))


@router.post("/plans/{plan_id}/publish", response_model=SuccessResponse[PlanOut])
async def publish_plan(
    plan_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(UPDATE)
):
    await plans.publish_plan(db, plan_id, _actor(user))
    await _audit(db, request, user, "publish", "plans", plan_id)
    return SuccessResponse(data=await plans.get_plan(db, plan_id))


@router.delete("/plans/{plan_id}", response_model=SuccessResponse[dict])
async def delete_plan(
    plan_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db), user: dict = Depends(DELETE)
):
    await plans.delete_plan(db, plan_id)
    await _audit(db, request, user, "delete", "plans", plan_id)
    return SuccessResponse(data={"deleted": True})
