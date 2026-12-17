"""Curriculum materials (design v3 board 07/08).

The Head Coach writes them and they are used as soon as they are active;
there is no approval step. Rules worth knowing:

- a material lives in a subcategory, never in a top category;
- a prerequisite may not come from a higher tier, and the chain may not loop;
- a material another one builds on cannot be deleted (switch it off).
"""
import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.curriculum import (
    CurriculumCategory,
    CurriculumMaterial,
    CurriculumReference,
    MaterialPrerequisite,
)
from app.models.training import TrainingDiscipline, TrainingTier

logger = logging.getLogger(__name__)


def _invalid(message: str) -> AppException:
    return AppException(code="VALIDATION_ERROR", message=message, status_code=422)


def _conflict(message: str) -> AppException:
    return AppException(code="CONFLICT", message=message, status_code=409)


async def get_material(db: AsyncSession, material_id: uuid.UUID) -> CurriculumMaterial:
    row = await db.get(CurriculumMaterial, material_id)
    if row is None:
        raise AppException(code="NOT_FOUND", message="Materi tidak ditemukan", status_code=404)
    return row


async def list_materials(db: AsyncSession) -> list[CurriculumMaterial]:
    return list(
        (
            await db.execute(
                select(CurriculumMaterial).order_by(
                    CurriculumMaterial.order_index, CurriculumMaterial.name
                )
            )
        ).scalars().all()
    )


async def _subcategory(db, subcategory_id: uuid.UUID) -> CurriculumCategory:
    sub = await db.get(CurriculumCategory, subcategory_id)
    if sub is None:
        raise _invalid("Subkategori tidak ditemukan")
    if sub.parent_id is None:
        raise _invalid("Materi disimpan di subkategori, bukan di kategori utama")
    return sub


async def _tier_rank(db) -> dict[uuid.UUID, int]:
    rows = (await db.execute(select(TrainingTier.id).order_by(TrainingTier.order_index))).all()
    return {tid: i for i, (tid,) in enumerate(rows)}


async def _disciplines(db, ids: list[uuid.UUID]) -> list[TrainingDiscipline]:
    unique = list(dict.fromkeys(ids))
    if not unique:
        return []
    rows = (
        await db.execute(select(TrainingDiscipline).where(TrainingDiscipline.id.in_(unique)))
    ).scalars().all()
    if len(rows) != len(unique):
        raise _invalid("Ada disiplin yang tidak ditemukan")
    by_id = {r.id: r for r in rows}
    return [by_id[i] for i in unique]


async def _prerequisites(
    db, material_id: uuid.UUID | None, tier_id: uuid.UUID, ids: list[uuid.UUID]
) -> list[CurriculumMaterial]:
    unique = list(dict.fromkeys(ids))
    if not unique:
        return []
    if material_id is not None and material_id in unique:
        raise _invalid("Materi tidak bisa menjadi prasyarat dirinya sendiri")
    rows = (
        await db.execute(select(CurriculumMaterial).where(CurriculumMaterial.id.in_(unique)))
    ).scalars().all()
    if len(rows) != len(unique):
        raise _invalid("Ada prasyarat yang tidak ditemukan")

    rank = await _tier_rank(db)
    mine = rank.get(tier_id, 0)
    higher = [r.name for r in rows if rank.get(r.tier_id, 0) > mine]
    if higher:
        raise _invalid(f"Prasyarat tidak boleh dari level yang lebih tinggi: {', '.join(higher)}")

    if material_id is not None:
        # A loop exists if this material is already (indirectly) required by
        # one of its new prerequisites. Walk "is required by" upward.
        links = (await db.execute(select(MaterialPrerequisite))).scalars().all()
        needs: dict[uuid.UUID, set[uuid.UUID]] = {}
        for link in links:
            needs.setdefault(link.material_id, set()).add(link.prerequisite_id)
        seen: set[uuid.UUID] = set()
        stack = list(unique)
        while stack:
            current = stack.pop()
            if current == material_id:
                raise _invalid("Prasyarat tidak boleh melingkar")
            if current in seen:
                continue
            seen.add(current)
            stack.extend(needs.get(current, ()))
    by_id = {r.id: r for r in rows}
    return [by_id[i] for i in unique]


async def _assert_code_free(db, code: str | None, exclude: uuid.UUID | None = None) -> None:
    if not code:
        return
    query = select(CurriculumMaterial.id).where(CurriculumMaterial.code == code)
    if exclude is not None:
        query = query.where(CurriculumMaterial.id != exclude)
    if (await db.execute(query)).first() is not None:
        raise _conflict(f"Kode materi '{code}' sudah dipakai")


async def list_references(db: AsyncSession) -> list[CurriculumReference]:
    return list(
        (await db.execute(select(CurriculumReference).order_by(CurriculumReference.code))).scalars()
    )


async def _assert_name_free(db, name: str, exclude: uuid.UUID | None = None) -> None:
    query = select(CurriculumMaterial.id).where(func.lower(CurriculumMaterial.name) == name.lower())
    if exclude is not None:
        query = query.where(CurriculumMaterial.id != exclude)
    if (await db.execute(query)).first() is not None:
        raise _conflict(f"Nama materi '{name}' sudah dipakai")


async def _commit(db: AsyncSession, name: str) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        logger.warning("curriculum material write refused: %s", exc.orig)
        if is_unique_violation(exc):
            raise _conflict(f"Nama atau kode materi '{name}' sudah dipakai") from None
        raise _conflict("Data terkait berubah saat menyimpan; muat ulang lalu coba lagi") from None


async def _reload(db, material_id: uuid.UUID) -> CurriculumMaterial:
    row = await db.get(CurriculumMaterial, material_id, populate_existing=True)
    if row is None:
        raise AppException(code="NOT_FOUND", message="Materi tidak ditemukan", status_code=404)
    return row


_PLAIN = (
    "measurement", "objective", "steps", "rubric", "risk", "protective_gear",
    "equipment", "dose", "video_url", "order_index", "is_active",
    "code", "modality", "age_group", "safety_notes", "sources", "video_note", "prerequisite_note", "unlock_note",
)


def _apply(row: CurriculumMaterial, payload, fields: set[str]) -> None:
    for name in _PLAIN:
        if name not in fields:
            continue
        value = getattr(payload, name)
        if value is None and name in ("steps", "rubric", "order_index", "is_active", "risk"):
            continue  # not nullable: null means "leave as is"
        setattr(row, name, value)
    if "mistakes" in fields and payload.mistakes is not None:
        row.mistakes = [m.model_dump() for m in payload.mistakes]


async def create_material(db: AsyncSession, payload) -> CurriculumMaterial:
    name = payload.name.strip()
    sub = await _subcategory(db, payload.subcategory_id)
    if await db.get(TrainingTier, payload.tier_id) is None:
        raise _invalid("Level tidak ditemukan")
    await _assert_name_free(db, name)
    await _assert_code_free(db, payload.code)
    disciplines = await _disciplines(db, payload.discipline_ids or [])
    prerequisites = await _prerequisites(db, None, payload.tier_id, payload.prerequisite_ids or [])
    order = payload.order_index
    if order is None:
        order = (
            await db.execute(
                select(func.coalesce(func.max(CurriculumMaterial.order_index), -1)).where(
                    CurriculumMaterial.subcategory_id == sub.id
                )
            )
        ).scalar_one() + 1

    row = CurriculumMaterial(
        subcategory_id=sub.id,
        name=name,
        tier_id=payload.tier_id,
        required=sub.default_required if payload.required is None else payload.required,
        order_index=order,
    )
    _apply(row, payload, set(payload.model_fields_set) - {"order_index"})
    row.disciplines = disciplines
    row.prerequisites = prerequisites
    db.add(row)
    await _commit(db, name)
    return await _reload(db, row.id)


async def update_material(db: AsyncSession, material_id: uuid.UUID, payload) -> CurriculumMaterial:
    row = await get_material(db, material_id)
    fields = set(payload.model_fields_set)

    # Decide everything before changing the row: a check query autoflushes.
    if payload.subcategory_id is not None:
        await _subcategory(db, payload.subcategory_id)
    tier_id = payload.tier_id or row.tier_id
    if payload.tier_id is not None and await db.get(TrainingTier, payload.tier_id) is None:
        raise _invalid("Level tidak ditemukan")
    name = payload.name.strip() if payload.name is not None else row.name
    if name.lower() != row.name.lower():
        await _assert_name_free(db, name, exclude=row.id)
    if "code" in fields:
        await _assert_code_free(db, payload.code, exclude=row.id)
    disciplines = (
        await _disciplines(db, payload.discipline_ids) if payload.discipline_ids is not None else None
    )
    prereq_ids = (
        payload.prerequisite_ids if payload.prerequisite_ids is not None else row.prerequisite_ids
    )
    prerequisites = None
    if payload.prerequisite_ids is not None or payload.tier_id is not None:
        prerequisites = await _prerequisites(db, row.id, tier_id, prereq_ids)
    if payload.tier_id is not None:
        # Moving down a tier must not leave a material above it depending on it.
        rank = await _tier_rank(db)
        dependants = (
            await db.execute(
                select(CurriculumMaterial)
                .join(MaterialPrerequisite, MaterialPrerequisite.material_id == CurriculumMaterial.id)
                .where(MaterialPrerequisite.prerequisite_id == row.id)
            )
        ).scalars().all()
        lower = [d.name for d in dependants if rank.get(d.tier_id, 0) < rank.get(tier_id, 0)]
        if lower:
            raise _invalid(
                f"Level terlalu tinggi: materi ini prasyarat untuk level di bawahnya ({', '.join(lower)})"
            )

    if payload.subcategory_id is not None:
        row.subcategory_id = payload.subcategory_id
    row.tier_id = tier_id
    row.name = name
    if payload.required is not None:
        row.required = payload.required
    _apply(row, payload, fields)
    if disciplines is not None:
        row.disciplines = disciplines
    if prerequisites is not None:
        row.prerequisites = prerequisites
    await _commit(db, name)
    return await _reload(db, material_id)


async def delete_material(db: AsyncSession, material_id: uuid.UUID) -> None:
    row = await get_material(db, material_id)
    label = row.name
    used = (
        await db.execute(
            select(func.count()).where(MaterialPrerequisite.prerequisite_id == material_id)
        )
    ).scalar_one()
    if used:
        raise _conflict(
            f"'{label}' menjadi prasyarat {used} materi lain. Nonaktifkan saja agar rantainya tetap utuh."
        )
    await db.delete(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _conflict(f"'{label}' masih dipakai data lain. Nonaktifkan saja.") from exc


async def material_count(db: AsyncSession, subcategory_id: uuid.UUID) -> int:
    return (
        await db.execute(
            select(func.count()).where(CurriculumMaterial.subcategory_id == subcategory_id)
        )
    ).scalar_one()
