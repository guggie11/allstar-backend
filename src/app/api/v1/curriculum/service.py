"""Curriculum category rules.

Refusals worth knowing: no third level, no edit of `code`, no delete of a
category that still holds subcategories (switch it off instead).
"""
import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.curriculum_seed import slugify
from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.curriculum import CurriculumCategory
from app.schemas.curriculum import (
    CreateCurriculumCategoryRequest,
    UpdateCurriculumCategoryRequest,
)

logger = logging.getLogger(__name__)

CODE_MAX = CurriculumCategory.__table__.c.code.type.length


def _invalid(message: str) -> AppException:
    return AppException(code="VALIDATION_ERROR", message=message, status_code=422)


async def _commit(db: AsyncSession, duplicate: str) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        logger.warning("curriculum category write refused: %s", exc.orig)
        if is_unique_violation(exc):
            raise AppException(code="CONFLICT", message=duplicate, status_code=409) from None
        raise AppException(
            code="CONFLICT",
            message="Data terkait berubah saat menyimpan; muat ulang lalu coba lagi",
            status_code=409,
        ) from None


async def get_category(db: AsyncSession, category_id: uuid.UUID) -> CurriculumCategory:
    row = await db.get(CurriculumCategory, category_id)
    if row is None:
        raise AppException(code="NOT_FOUND", message="Kategori tidak ditemukan", status_code=404)
    return row


async def _child_count(db: AsyncSession, category_id: uuid.UUID) -> int:
    return (
        await db.execute(
            select(func.count(CurriculumCategory.id)).where(CurriculumCategory.parent_id == category_id)
        )
    ).scalar_one()


async def _valid_parent(db: AsyncSession, parent_id: uuid.UUID) -> CurriculumCategory:
    parent = await db.get(CurriculumCategory, parent_id)
    if parent is None:
        raise _invalid("Kategori induk tidak ditemukan")
    if parent.parent_id is not None:
        raise _invalid("Subkategori tidak bisa punya subkategori; kurikulum maksimal dua tingkat")
    return parent


async def _assert_name_free(
    db: AsyncSession, name: str, parent_id: uuid.UUID | None, exclude: uuid.UUID | None = None
) -> None:
    """A clear 409 before the database's unique index gives a generic one.

    The index is the guarantee (two requests can both pass this check); this
    only makes the common case read well.
    """
    query = select(CurriculumCategory.id).where(
        func.lower(CurriculumCategory.name) == name.lower(),
        CurriculumCategory.parent_id == parent_id
        if parent_id is not None
        else CurriculumCategory.parent_id.is_(None),
    )
    if exclude is not None:
        query = query.where(CurriculumCategory.id != exclude)
    if (await db.execute(query)).first() is not None:
        where = "kategori ini" if parent_id is not None else "kategori utama"
        raise AppException(
            code="CONFLICT", message=f"Nama '{name}' sudah dipakai di {where}", status_code=409
        )


async def _unique_code(db: AsyncSession, base: str) -> str:
    base = base[:CODE_MAX].strip("-") or "kategori"
    code, n = base, 2
    while (
        await db.execute(select(CurriculumCategory.id).where(CurriculumCategory.code == code))
    ).first() is not None:
        suffix = f"-{n}"
        code = base[: CODE_MAX - len(suffix)] + suffix
        n += 1
    return code


async def list_tree(db: AsyncSession, active_only: bool = False) -> list[dict]:
    rows = (
        await db.execute(
            select(CurriculumCategory).order_by(CurriculumCategory.order_index, CurriculumCategory.name)
        )
    ).scalars().all()
    tops = [r for r in rows if r.parent_id is None and (r.is_active or not active_only)]
    out = []
    for top in tops:
        children = [
            r for r in rows if r.parent_id == top.id and (r.is_active or not active_only)
        ]
        node = {c.key: getattr(top, c.key) for c in CurriculumCategory.__table__.columns}
        node["children"] = children
        out.append(node)
    return out


async def create_category(
    db: AsyncSession, payload: CreateCurriculumCategoryRequest
) -> CurriculumCategory:
    parent = await _valid_parent(db, payload.parent_id) if payload.parent_id else None

    def inherit(value, attr, fallback):
        if value is not None:
            return value
        return getattr(parent, attr) if parent is not None else fallback

    if payload.order_index is not None:
        order_index = payload.order_index
    else:
        order_index = (
            await db.execute(
                select(func.coalesce(func.max(CurriculumCategory.order_index), -1)).where(
                    CurriculumCategory.parent_id == payload.parent_id
                    if payload.parent_id
                    else CurriculumCategory.parent_id.is_(None)
                )
            )
        ).scalar_one() + 1

    await _assert_name_free(db, payload.name.strip(), payload.parent_id)

    base = slugify(payload.name)
    code = await _unique_code(db, f"{parent.code}-{base}" if parent else base)
    row = CurriculumCategory(
        parent_id=payload.parent_id,
        code=code,
        name=payload.name.strip(),
        description=payload.description,
        color=inherit(payload.color, "color", None),
        icon=inherit(payload.icon, "icon", None),
        default_measurement=inherit(payload.default_measurement, "default_measurement", "rubric"),
        default_required=inherit(payload.default_required, "default_required", True),
        order_index=order_index,
    )
    db.add(row)
    await _commit(db, duplicate=f"Nama '{row.name}' sudah dipakai di level ini")
    await db.refresh(row)
    return row


async def update_category(
    db: AsyncSession, category_id: uuid.UUID, payload: UpdateCurriculumCategoryRequest
) -> CurriculumCategory:
    row = await get_category(db, category_id)
    fields = payload.model_fields_set

    # Decide everything before touching the row: a check query autoflushes
    # pending changes, and a flush that breaks the unique index leaves the
    # session unusable instead of returning a clean 409.
    target_parent = row.parent_id
    if "parent_id" in fields and payload.parent_id != row.parent_id:
        if payload.parent_id is None:
            raise _invalid("Subkategori tidak bisa dijadikan kategori utama")
        if row.parent_id is None:
            raise _invalid("Kategori utama tidak bisa dipindah menjadi subkategori")
        if payload.parent_id == row.id:
            raise _invalid("Kategori tidak bisa menjadi induk dirinya sendiri")
        await _valid_parent(db, payload.parent_id)
        target_parent = payload.parent_id

    new_name = payload.name.strip() if payload.name is not None else row.name
    if new_name.lower() != row.name.lower() or target_parent != row.parent_id:
        await _assert_name_free(db, new_name, target_parent, exclude=row.id)
    row.parent_id = target_parent

    for name in ("name", "default_measurement", "default_required", "order_index", "is_active"):
        if name in fields and getattr(payload, name) is not None:
            value = getattr(payload, name)
            setattr(row, name, value.strip() if name == "name" else value)
    # Nullable columns: an explicit null clears them.
    for name in ("description", "color", "icon"):
        if name in fields:
            setattr(row, name, getattr(payload, name))

    await _commit(db, duplicate=f"Nama '{row.name}' sudah dipakai di level ini")
    await db.refresh(row)
    return row


async def delete_category(db: AsyncSession, category_id: uuid.UUID) -> None:
    row = await get_category(db, category_id)
    label = row.name  # read now: a failed delete expires the instance

    from app.api.v1.curriculum.materials import material_count

    materials = await material_count(db, category_id)
    if materials:
        raise AppException(
            code="CONFLICT",
            message=f"'{label}' masih berisi {materials} materi. Nonaktifkan saja agar data tetap utuh.",
            status_code=409,
        )
    children = await _child_count(db, category_id)
    if children:
        raise AppException(
            code="CONFLICT",
            message=f"'{label}' masih berisi {children} subkategori. Nonaktifkan saja agar data tetap utuh.",
            status_code=409,
        )
    try:
        await db.delete(row)
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        await db.refresh(row)
        raise AppException(
            code="CONFLICT",
            message=f"'{label}' masih dipakai data lain. Nonaktifkan saja agar data tetap utuh.",
            status_code=409,
        ) from exc
