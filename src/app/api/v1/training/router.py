"""Training reference data API (PRD v1.4, F-31)."""
import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.api.v1.training import service
from app.core.audit import audit_after_commit
from app.models.training import ClassLevel, Program, TrainingDiscipline, TrainingTier, Venue
from app.schemas.common import SuccessResponse
from app.schemas.training import (
    ClassLevelCreate,
    ClassLevelResponse,
    ClassLevelUpdate,
    CoachRef,
    ColoredCreate,
    ColoredResponse,
    ColoredUpdate,
    ProgramCreate,
    ProgramResponse,
    ProgramUpdate,
    VenueCreate,
    VenueResponse,
    VenueUpdate,
)

router = APIRouter(prefix="/training", tags=["training"])

READ = require_permission("training.read")
CREATE = require_permission("training.create")
UPDATE = require_permission("training.update")
DELETE = require_permission("training.delete")


async def _audit(db, request, user, action, module, entity_id, refresh=()):
    await audit_after_commit(
        db,
        user_id=user.get("sub"),
        action=action,
        module=f"training-{module}",
        entity_id=str(entity_id),
        request=request,
        refresh=refresh,
    )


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
    """Users who may lead a class: those holding the Pelatih or Head Coach role."""
    return SuccessResponse(data=await service.list_coaches(db))


# ── Class levels ───────────────────────────────────────────────────────────


@router.get("/class-levels", response_model=SuccessResponse[list[ClassLevelResponse]])
async def list_levels(db: AsyncSession = Depends(get_db), _: dict = Depends(READ)):
    rows = await service.list_rows(db, ClassLevel)
    return SuccessResponse(data=[service.level_out(r) for r in rows])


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
    return SuccessResponse(data=service.level_out(row))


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
    return SuccessResponse(data=service.level_out(row))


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
    return SuccessResponse(data=await service.list_rows(db, Program))


@router.post("/programs", response_model=SuccessResponse[ProgramResponse], status_code=201)
async def create_program(
    payload: ProgramCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(CREATE),
):
    row = await service.create_program(db, payload)
    await _audit(db, request, user, "create", "programs", row.id, (row,))
    return SuccessResponse(data=row)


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
    return SuccessResponse(data=row)


@router.delete("/programs/{row_id}", response_model=SuccessResponse[dict])
async def delete_program(
    row_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(DELETE),
):
    await service.delete_row(db, Program, row_id)
    await _audit(db, request, user, "delete", "programs", row_id)
    return SuccessResponse(data={"deleted": True})
