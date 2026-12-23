"""Training reference data rules (F-31).

The same four rules hold for every table, so they live in one place:
names are unique ignoring case, order is a non-negative position, a row
something points at is switched off instead of deleted, and every check
runs before the row is touched (a check query autoflushes pending changes,
and a flush that breaks an index leaves the session unusable).
"""
import logging
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumMaterial, MaterialDiscipline
from app.models.rbac import Role, UserRole
from app.models.registration import Athlete
from app.models.training import (
    ClassLevel,
    ClassLevelCoach,
    ClassLevelDiscipline,
    Program,
    ProgramLevel,
    ProgramSlot,
    TrainingDiscipline,
    TrainingTier,
    Venue,
)
from app.models.user import User

logger = logging.getLogger(__name__)

COACH_ROLE_SLUGS = ("coach", "head-coach")

#: Shown in messages: "Disiplin 'X' sudah ada".
LABELS = {
    TrainingDiscipline: "Disiplin",
    TrainingTier: "Tingkat",
    Venue: "Tempat",
    ClassLevel: "Level kelas",
    Program: "Program",
}

# Nullable text columns: an explicit null in a PATCH clears them.
CLEARABLE = ("description", "color", "address", "capacity", "alias", "sessions_per_month")


def _conflict(message: str) -> AppException:
    return AppException(code="CONFLICT", message=message, status_code=409)


def _invalid(message: str) -> AppException:
    return AppException(code="VALIDATION_ERROR", message=message, status_code=422)


async def _usage(db: AsyncSession, model) -> dict[uuid.UUID, int]:
    """How many rows point at each row of `model`."""
    if model in (TrainingDiscipline, TrainingTier):
        # Class levels and curriculum materials both point at these.
        if model is TrainingDiscipline:
            stmts = (
                select(ClassLevelDiscipline.discipline_id, func.count()).group_by(
                    ClassLevelDiscipline.discipline_id
                ),
                select(MaterialDiscipline.discipline_id, func.count()).group_by(
                    MaterialDiscipline.discipline_id
                ),
            )
        else:
            stmts = (
                select(ClassLevel.tier_id, func.count()).group_by(ClassLevel.tier_id),
                select(CurriculumMaterial.tier_id, func.count()).group_by(CurriculumMaterial.tier_id),
            )
        usage: dict[uuid.UUID, int] = {}
        for stmt in stmts:
            for key, n in (await db.execute(stmt)).all():
                usage[key] = usage.get(key, 0) + n
        return usage
    elif model is Venue:
        stmt = (
            select(ProgramSlot.venue_id, func.count())
            .where(ProgramSlot.venue_id.is_not(None))
            .group_by(ProgramSlot.venue_id)
        )
    elif model is ClassLevel:
        # Programs that take the class, plus slots reserved for it.
        usage: dict[uuid.UUID, int] = {}
        for stmt in (
            select(ProgramLevel.class_level_id, func.count()).group_by(ProgramLevel.class_level_id),
            select(ProgramSlot.class_level_id, func.count())
            .where(ProgramSlot.class_level_id.is_not(None))
            .group_by(ProgramSlot.class_level_id),
        ):
            for key, n in (await db.execute(stmt)).all():
                usage[key] = usage.get(key, 0) + n
        return usage
    else:
        return {}
    return {key: n for key, n in (await db.execute(stmt)).all()}


async def list_rows(db: AsyncSession, model) -> list:
    rows = (
        await db.execute(select(model).order_by(model.order_index, model.name))
    ).scalars().all()
    usage = await _usage(db, model)
    for row in rows:
        row.used = usage.get(row.id, 0)
    return list(rows)


async def get_row(db: AsyncSession, model, row_id: uuid.UUID):
    row = await db.get(model, row_id)
    if row is None:
        raise AppException(
            code="NOT_FOUND", message=f"{LABELS[model]} tidak ditemukan", status_code=404
        )
    return row


async def _assert_name_free(db, model, name: str, exclude: uuid.UUID | None = None) -> None:
    stmt = select(model.id).where(func.lower(model.name) == name.lower())
    if exclude is not None:
        stmt = stmt.where(model.id != exclude)
    if (await db.execute(stmt)).first() is not None:
        raise _conflict(f"{LABELS[model]} '{name}' sudah ada")


async def _next_order(db, model) -> int:
    top = (await db.execute(select(func.max(model.order_index)))).scalar_one()
    return 0 if top is None else top + 1


async def _commit(db: AsyncSession, model, name: str) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        logger.warning("training write refused: %s", exc.orig)
        if is_unique_violation(exc):
            raise _conflict(f"{LABELS[model]} '{name}' sudah ada") from None
        raise _conflict("Data terkait berubah saat menyimpan; muat ulang lalu coba lagi") from None


def _apply(row, payload, fields: set[str], skip: tuple[str, ...] = ()) -> None:
    for name in fields:
        if name in skip:
            continue
        value = getattr(payload, name)
        if value is None and name not in CLEARABLE:
            continue  # a null on a required column means "leave it"
        setattr(row, name, value.strip() if name == "name" else value)


async def _reload(db, model, row_id):
    """Fresh copy with relationships, plus its usage count."""
    row = await db.get(model, row_id, populate_existing=True)
    if row is None:
        raise AppException(code="NOT_FOUND", message=f"{LABELS[model]} tidak ditemukan", status_code=404)
    row.used = (await _usage(db, model)).get(row.id, 0)
    return row


# ── Plain reference tables: disciplines, tiers, venues ─────────────────────


async def create_row(db: AsyncSession, model, payload):
    name = payload.name.strip()
    await _assert_name_free(db, model, name)
    fields = set(payload.model_fields_set) | {"name"}
    row = model(order_index=await _next_order(db, model))
    _apply(row, payload, fields)
    db.add(row)
    await _commit(db, model, name)
    return await _reload(db, model, row.id)


async def update_row(db: AsyncSession, model, row_id: uuid.UUID, payload):
    row = await get_row(db, model, row_id)
    fields = set(payload.model_fields_set)
    if payload.name is not None and payload.name.strip().lower() != row.name.lower():
        await _assert_name_free(db, model, payload.name.strip(), exclude=row.id)
    _apply(row, payload, fields)
    await _commit(db, model, row.name)
    return await _reload(db, model, row_id)


async def delete_row(db: AsyncSession, model, row_id: uuid.UUID) -> str:
    row = await get_row(db, model, row_id)
    label = row.name  # read now: a failed delete expires the instance
    used = (await _usage(db, model)).get(row_id, 0)
    if used:
        raise _conflict(f"'{label}' masih dipakai {used} data. Nonaktifkan saja agar riwayat tetap utuh.")
    try:
        await db.delete(row)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _conflict(
            f"'{label}' masih dipakai data lain. Nonaktifkan saja agar riwayat tetap utuh."
        ) from None
    return label


# ── Class levels ───────────────────────────────────────────────────────────


async def list_coaches(db: AsyncSession) -> list[User]:
    stmt = (
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.slug.in_(COACH_ROLE_SLUGS), User.deleted_at.is_(None))
        .distinct()
        .order_by(User.name)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _check_level_refs(db, tier_id, coach_ids, discipline_ids) -> tuple[list[TrainingDiscipline], list[CoachProfile]]:
    if tier_id is not None and await db.get(TrainingTier, tier_id) is None:
        raise _invalid("Tingkat tidak ditemukan")
    coaches: list[CoachProfile] = []
    if coach_ids is not None:
        unique = list(dict.fromkeys(coach_ids))
        found = {
            c.id: c
            for c in (await db.execute(select(CoachProfile).where(CoachProfile.id.in_(unique)))).scalars()
        }
        if len(found) != len(unique):
            raise _invalid("Ada coach yang tidak ditemukan")
        coaches = [found[i] for i in unique]
    disciplines: list[TrainingDiscipline] = []
    if discipline_ids is not None:
        unique = list(dict.fromkeys(discipline_ids))
        found_d = (
            await db.execute(select(TrainingDiscipline).where(TrainingDiscipline.id.in_(unique)))
        ).scalars().all()
        if len(found_d) != len(unique):
            raise _invalid("Ada disiplin yang tidak ditemukan")
        by_id = {d.id: d for d in found_d}
        disciplines = [by_id[i] for i in unique]
    return disciplines, coaches


async def member_counts(db: AsyncSession, level_ids: list[uuid.UUID] | None = None) -> dict[uuid.UUID, int]:
    """Members (status active, excludes cuti/nonaktif) per level (contract §Kelas)."""
    stmt = (
        select(Athlete.level_id, func.count())
        .where(Athlete.status == "active", Athlete.level_id.is_not(None))
        .group_by(Athlete.level_id)
    )
    if level_ids is not None:
        stmt = stmt.where(Athlete.level_id.in_(level_ids))
    return dict((await db.execute(stmt)).all())


async def _set_level_coaches(db: AsyncSession, level_id: uuid.UUID, coaches: list[CoachProfile]) -> None:
    """Replace a level's whole coach list, in the given order (decision 2)."""
    await db.execute(delete(ClassLevelCoach).where(ClassLevelCoach.class_level_id == level_id))
    for i, c in enumerate(coaches, start=1):
        db.add(ClassLevelCoach(class_level_id=level_id, coach_profile_id=c.id, position=i))


async def create_level(db: AsyncSession, payload) -> ClassLevel:
    name = payload.name.strip()
    await _assert_name_free(db, ClassLevel, name)
    disciplines, coaches = await _check_level_refs(
        db, payload.tier_id, payload.coach_ids, payload.discipline_ids
    )
    row = ClassLevel(order_index=await _next_order(db, ClassLevel))
    _apply(row, payload, set(payload.model_fields_set) | {"name", "tier_id"}, skip=("discipline_ids", "coach_ids"))
    row.disciplines = disciplines
    db.add(row)
    await db.flush()
    await _set_level_coaches(db, row.id, coaches)
    await _commit(db, ClassLevel, name)
    return await _reload(db, ClassLevel, row.id)


async def update_level(db: AsyncSession, row_id: uuid.UUID, payload) -> ClassLevel:
    row = await get_row(db, ClassLevel, row_id)
    fields = set(payload.model_fields_set)
    if payload.name is not None and payload.name.strip().lower() != row.name.lower():
        await _assert_name_free(db, ClassLevel, payload.name.strip(), exclude=row.id)
    disciplines, coaches = await _check_level_refs(
        db, payload.tier_id, payload.coach_ids, payload.discipline_ids
    )
    _apply(row, payload, fields, skip=("discipline_ids", "coach_ids"))
    if payload.discipline_ids is not None:
        row.disciplines = disciplines
    if payload.coach_ids is not None:
        await _set_level_coaches(db, row.id, coaches)
    await _commit(db, ClassLevel, row.name)
    return await _reload(db, ClassLevel, row_id)


# ── Programs ───────────────────────────────────────────────────────────────


async def _check_slot_refs(db, model, ids: set, kept: set, noun: str) -> None:
    """Every id must exist; a new one must also be active.

    ``kept`` are the ids the program already points at. A program that still
    uses a venue or class level switched off later can be saved unchanged,
    but nobody can pick a switched-off one for a new slot (it would be a
    schedule that no picker shows).
    """
    if not ids:
        return
    found = dict(
        (await db.execute(select(model.id, model.is_active).where(model.id.in_(ids)))).all()
    )
    if len(found) != len(ids):
        raise _invalid(f"Ada {noun} yang tidak ditemukan")
    if any(not found[i] and i not in kept for i in ids):
        raise _invalid(f"Ada {noun} yang sudah nonaktif. Aktifkan dulu atau pilih yang lain.")


async def _build_slots(db, slots, current: list[ProgramSlot] = ()) -> list[ProgramSlot]:
    await _check_slot_refs(
        db,
        Venue,
        {s.venue_id for s in slots if s.venue_id},
        {s.venue_id for s in current if s.venue_id},
        "tempat",
    )
    await _check_slot_refs(
        db,
        ClassLevel,
        {s.class_level_id for s in slots if s.class_level_id},
        {s.class_level_id for s in current if s.class_level_id},
        "level kelas",
    )
    return [ProgramSlot(**s.model_dump()) for s in slots]


async def _program_levels(db, level_ids, slots, current_ids: set) -> list[ClassLevel]:
    """The classes a program takes. New picks must be active, like slots;
    a slot reserved for one class must be for a class the program takes."""
    unique = list(dict.fromkeys(level_ids))
    await _check_slot_refs(db, ClassLevel, set(unique), current_ids, "level kelas")
    levels = (
        await db.execute(select(ClassLevel).where(ClassLevel.id.in_(unique)))
    ).scalars().all() if unique else []
    taken = {lv.id for lv in levels}
    if any(s.class_level_id and s.class_level_id not in taken for s in slots):
        raise _invalid("Slot untuk satu level harus memakai level yang ikut program ini")
    by_id = {lv.id: lv for lv in levels}
    return [by_id[i] for i in unique]


async def create_program(db: AsyncSession, payload) -> Program:
    name = payload.name.strip()
    await _assert_name_free(db, Program, name)
    slots = await _build_slots(db, payload.slots)
    levels = await _program_levels(db, payload.level_ids, payload.slots, set())
    row = Program(order_index=await _next_order(db, Program))
    _apply(row, payload, set(payload.model_fields_set) | {"name"}, skip=("slots", "level_ids"))
    row.slots = slots
    row.levels = levels
    db.add(row)
    await _commit(db, Program, name)
    return await _reload(db, Program, row.id)


async def update_program(db: AsyncSession, row_id: uuid.UUID, payload) -> Program:
    row = await get_row(db, Program, row_id)
    fields = set(payload.model_fields_set)
    if payload.name is not None and payload.name.strip().lower() != row.name.lower():
        await _assert_name_free(db, Program, payload.name.strip(), exclude=row.id)
    slots = (
        await _build_slots(db, payload.slots, row.slots) if payload.slots is not None else None
    )
    # Either side may change; the pair is checked as it will be saved.
    levels = None
    if payload.level_ids is not None or payload.slots is not None:
        current = {lv.id for lv in row.levels}
        level_ids = payload.level_ids if payload.level_ids is not None else list(current)
        levels = await _program_levels(
            db, level_ids, payload.slots if payload.slots is not None else row.slots, current
        )
    _apply(row, payload, fields, skip=("slots", "level_ids"))
    if slots is not None:
        row.slots = slots
    if payload.level_ids is not None:
        row.levels = levels
    await _commit(db, Program, row.name)
    return await _reload(db, Program, row_id)


def level_out(row: ClassLevel, member_count: int = 0) -> dict:
    data = {c.key: getattr(row, c.key) for c in ClassLevel.__table__.columns}
    data["used"] = getattr(row, "used", 0)
    data["discipline_ids"] = [d.id for d in row.disciplines]
    data["coaches"] = [{"id": c.id, "name": c.user.name} for c in row.coaches]
    data["member_count"] = member_count
    return data
