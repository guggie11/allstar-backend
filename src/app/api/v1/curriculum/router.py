"""Curriculum API (PRD F-13a)."""
import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_permission
from app.api.v1.curriculum import service
from app.core.audit import audit_after_commit
from app.schemas.common import SuccessResponse
from app.schemas.curriculum import (
    CreateCurriculumCategoryRequest,
    CurriculumCategoryNode,
    CurriculumCategoryResponse,
    UpdateCurriculumCategoryRequest,
)

router = APIRouter(prefix="/curriculum", tags=["curriculum"])


@router.get("/categories", response_model=SuccessResponse[list[CurriculumCategoryNode]])
async def list_categories(
    active_only: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    _: dict = Depends(require_permission("curriculum.read")),
):
    """Categories with their subcategories. The management screen asks for
    everything; pickers pass active_only so switched-off rows stay out."""
    return SuccessResponse(data=await service.list_tree(db, active_only=active_only))


@router.post(
    "/categories", response_model=SuccessResponse[CurriculumCategoryResponse], status_code=201
)
async def create_category(
    payload: CreateCurriculumCategoryRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("curriculum.create")),
):
    row = await service.create_category(db, payload)
    await audit_after_commit(
        db, user_id=current_user.get("sub"), action="create",
        module="curriculum-categories", entity_id=str(row.id), request=request, refresh=(row,),
    )
    return SuccessResponse(data=row)


@router.patch(
    "/categories/{category_id}", response_model=SuccessResponse[CurriculumCategoryResponse]
)
async def update_category(
    category_id: uuid.UUID,
    payload: UpdateCurriculumCategoryRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("curriculum.update")),
):
    row = await service.update_category(db, category_id, payload)
    await audit_after_commit(
        db, user_id=current_user.get("sub"), action="update",
        module="curriculum-categories", entity_id=str(category_id), request=request, refresh=(row,),
    )
    return SuccessResponse(data=row)


@router.delete("/categories/{category_id}", response_model=SuccessResponse[dict])
async def delete_category(
    category_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("curriculum.delete")),
):
    await service.delete_category(db, category_id)
    await audit_after_commit(
        db, user_id=current_user.get("sub"), action="delete",
        module="curriculum-categories", entity_id=str(category_id), request=request,
    )
    return SuccessResponse(data={"deleted": True})
