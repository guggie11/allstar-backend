"""Training reference data rules (F-31).

The same four rules hold for every table, so they live in one place:
names are unique ignoring case, order is a non-negative position, a row
something points at is switched off instead of deleted, and every check
runs before the row is touched (a check query autoflushes pending changes,
and a flush that breaks an index leaves the session unusable).
"""
import logging
import uuid
from datetime import date, time

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.registration.service import club_today
from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumMaterial, MaterialDiscipline
from app.models.rbac import Role, UserRole
from app.models.registration import Athlete, TrialSession
from app.models.session import TrainingSession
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
from app.schemas.training import ScheduleIn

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
        # Active slots only (an inactive one no longer books the venue —
        # kontrak kelola-pelatihan-v7.md §L5), plus slot khusus trial
        # bookings (training_sessions.venue_id is SET NULL on delete, so it
        # is informational only and not counted as blocking usage).
        usage: dict[uuid.UUID, int] = {}
        for stmt in (
            select(ProgramSlot.venue_id, func.count())
            .where(ProgramSlot.venue_id.is_not(None), ProgramSlot.is_active.is_(True))
            .group_by(ProgramSlot.venue_id),
            select(TrialSession.venue_id, func.count())
            .where(TrialSession.venue_id.is_not(None))
            .group_by(TrialSession.venue_id),
        ):
            for key, n in (await db.execute(stmt)).all():
                usage[key] = usage.get(key, 0) + n
        return usage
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
    elif model is Program:
        # Athletes currently in the program, plus its session history
        # (both ondelete=RESTRICT — a hard delete would be refused anyway;
        # this just gives the FE/delete-confirm a real number up front,
        # kontrak kelola-pelatihan-v7.md §M3).
        usage: dict[uuid.UUID, int] = {}
        for stmt in (
            select(Athlete.program_id, func.count()).where(Athlete.program_id.is_not(None)).group_by(Athlete.program_id),
            select(TrainingSession.program_id, func.count()).group_by(TrainingSession.program_id),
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


async def delete_program(db: AsyncSession, row_id: uuid.UUID) -> str:
    """Program delete, with a message that actually says what's using it
    (review M3) instead of the generic one `delete_row` falls back to —
    both athlete membership and session history are ondelete=RESTRICT, so
    either one alone would otherwise surface as a bare IntegrityError."""
    row = await get_row(db, Program, row_id)
    label = row.name
    members = (
        await db.execute(
            select(func.count()).select_from(Athlete).where(Athlete.program_id == row_id)
        )
    ).scalar_one()
    sessions = (
        await db.execute(
            select(func.count()).select_from(TrainingSession).where(TrainingSession.program_id == row_id)
        )
    ).scalar_one()
    if members or sessions:
        bits = []
        if members:
            bits.append(f"{members} atlet")
        if sessions:
            bits.append("riwayat sesi")
        raise _conflict(f"Program '{label}' masih dipakai {' dan punya '.join(bits)}. Nonaktifkan saja.")
    try:
        await db.delete(row)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _conflict(f"Program '{label}' masih dipakai data lain. Nonaktifkan saja.") from None
    return label


# ── Class levels ───────────────────────────────────────────────────────────


async def list_coaches(db: AsyncSession) -> list[dict]:
    """Coach choices for a class level / member filter, keyed by COACH PROFILE id.

    class_level_coaches and Athlete.coach_profile_id reference coach_profiles,
    so the picker must hand out profile ids — handing out user ids made every
    pick fail with "Ada coach yang tidak ditemukan". A coach-role account
    without a profile cannot be assigned to a level and is not listed.
    """
    has_coach_role = (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id == User.id, Role.slug.in_(COACH_ROLE_SLUGS))
        .exists()
    )
    stmt = (
        select(CoachProfile.id, User.name)
        .join(User, User.id == CoachProfile.user_id)
        .where(User.deleted_at.is_(None), has_coach_role)
        .order_by(User.name)
    )
    return [{"id": pid, "name": name} for pid, name in (await db.execute(stmt)).all()]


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


async def _level_current_programs(db: AsyncSession, level_id: uuid.UUID) -> list[Program]:
    return list(
        (
            await db.execute(
                select(Program).join(ProgramLevel, ProgramLevel.program_id == Program.id)
                .where(ProgramLevel.class_level_id == level_id)
            )
        ).scalars()
    )


async def _active_member_count(db: AsyncSession, program_id: uuid.UUID, level_id: uuid.UUID) -> int:
    return (
        await db.execute(
            select(func.count()).select_from(Athlete).where(
                Athlete.status == "active", Athlete.program_id == program_id, Athlete.level_id == level_id,
            )
        )
    ).scalar_one()


async def _set_level_programs(db: AsyncSession, level: ClassLevel, program_ids: list[uuid.UUID]) -> None:
    """Design "Program" toggles on the Level form (kontrak
    kelola-pelatihan-v7.md §1, owner decision 24 Des 2026): replace which
    programs this level belongs to. Joining a schedule-managed program
    creates that level's slots automatically (program time, no override);
    leaving one deactivates/deletes its slots under the same §0 safety
    rules. Leaving a program the level still has ACTIVE members in is
    refused — they have to move program first, same spirit as every other
    "masih dipakai" guard in this module.
    """
    unique = list(dict.fromkeys(program_ids))
    current = await _level_current_programs(db, level.id)
    current_ids = {p.id for p in current}
    await _check_slot_refs(db, Program, set(unique), current_ids, "program")

    leaving = [p for p in current if p.id not in unique]
    blocked: list[tuple[Program, int]] = []
    for p in leaving:
        n = await _active_member_count(db, p.id, level.id)
        if n:
            blocked.append((p, n))
    if blocked:
        detail = ", ".join(f"'{p.name}' ({n} atlet)" for p, n in blocked)
        raise _conflict(
            f"'{level.name}' masih punya atlet aktif di {detail}. Pindahkan atlet ke program lain dulu."
        )

    joining_ids = [i for i in unique if i not in current_ids]
    joining = (
        list((await db.execute(select(Program).where(Program.id.in_(joining_ids)))).scalars())
        if joining_ids else []
    )
    # Lock every program this edit touches, in a consistent order (by id):
    # a level leaving program A and joining program B at the same time must
    # not deadlock against another request doing the reverse (review M2).
    touched = sorted({p.id for p in leaving + joining})
    if touched:
        await db.execute(select(Program.id).where(Program.id.in_(touched)).order_by(Program.id).with_for_update())

    for p in leaving:
        p.levels = [lv for lv in p.levels if lv.id != level.id]
    for p in joining:
        p.levels = [*p.levels, level]
    await db.flush()

    for p in sorted(leaving + joining, key=lambda p: p.id):
        await _regenerate_program_slots_for_levels(db, p)


async def create_level(db: AsyncSession, payload) -> ClassLevel:
    name = payload.name.strip()
    await _assert_name_free(db, ClassLevel, name)
    disciplines, coaches = await _check_level_refs(
        db, payload.tier_id, payload.coach_ids, payload.discipline_ids
    )
    row = ClassLevel(order_index=await _next_order(db, ClassLevel))
    _apply(
        row, payload, set(payload.model_fields_set) | {"name", "tier_id"},
        skip=("discipline_ids", "coach_ids", "program_ids"),
    )
    row.disciplines = disciplines
    db.add(row)
    await db.flush()
    await _set_level_coaches(db, row.id, coaches)
    if payload.program_ids:
        await _set_level_programs(db, row, payload.program_ids)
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
    _apply(row, payload, fields, skip=("discipline_ids", "coach_ids", "program_ids"))
    if payload.discipline_ids is not None:
        row.disciplines = disciplines
    if payload.coach_ids is not None:
        await _set_level_coaches(db, row.id, coaches)
    if payload.program_ids is not None:
        await _set_level_programs(db, row, payload.program_ids)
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


async def _validated_levels(db, level_ids, current_ids: set) -> list[ClassLevel]:
    """The classes a program takes. New picks must be active, like venues."""
    unique = list(dict.fromkeys(level_ids))
    await _check_slot_refs(db, ClassLevel, set(unique), current_ids, "level kelas")
    levels = (
        await db.execute(select(ClassLevel).where(ClassLevel.id.in_(unique)))
    ).scalars().all() if unique else []
    by_id = {lv.id: lv for lv in levels}
    return [by_id[i] for i in unique]


async def _program_levels(db, level_ids, slots, current_ids: set) -> list[ClassLevel]:
    """Legacy raw-`slots` path: a slot reserved for one class must be for a
    class the program takes, on top of the usual active/exists checks."""
    levels = await _validated_levels(db, level_ids, current_ids)
    taken = {lv.id for lv in levels}
    if any(s.class_level_id and s.class_level_id not in taken for s in slots):
        raise _invalid("Slot untuk satu level harus memakai level yang ikut program ini")
    return levels


# ── Program schedule (design form + per-level exceptions) ─────────────────
# kontrak kelola-pelatihan-v7.md §1: the backend owns the mapping from the
# design's Hari/Jam/Tempat + "Jam berbeda untuk level tertentu" + "Satu sesi
# bersama semua level" form into slots — the FE never computes a slot list
# itself. §0: whatever produces the desired slot list, applying it always
# goes through `_apply_slots_safely` (upsert in place, never a blind
# replace) because training_sessions.program_slot_id is ondelete=RESTRICT.

DAY_NAMES = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]


def _format_days(weekdays: list[int]) -> str:
    names = [DAY_NAMES[w] for w in weekdays]
    if len(names) == 2:
        return " & ".join(names)
    return ", ".join(names)


def _format_time_range(start: time, end: time) -> str:
    return f"{start:%H:%M}\u2013{end:%H:%M}"


def _schedule_text(
    days: list[int], start: time | None, end: time | None, venue_name: str | None,
    by_appointment: bool = False,
) -> str:
    if by_appointment:
        return "Sesuai janji"
    if not days or start is None or end is None:
        return "Tanpa jadwal tetap"
    return f"{_format_days(days)} \u00b7 {_format_time_range(start, end)} \u00b7 {venue_name or '[Tempat]'}"


def _overrides_as_dicts(overrides) -> list[dict]:
    out = []
    for o in overrides:
        if isinstance(o, dict):
            out.append(o)
        else:
            out.append({"class_level_id": o.class_level_id, "start_time": o.start_time, "end_time": o.end_time})
    return out


def _slots_from_schedule(
    days: list[int], start_time: time | None, end_time: time | None, venue_id,
    together: bool, by_appointment: bool, overrides: list[dict], level_ids: list[uuid.UUID],
) -> list[dict]:
    """kontrak kelola-pelatihan-v7.md §1 mapping:
    - "Sesuai janji" / no days / no time => no slots.
    - together => one slot per day, class_level_id NULL (program time/venue).
    - otherwise => one slot per day per level: the level's own override time
      if it has one, else the program's time; always the program's venue.
    """
    if by_appointment or not days or start_time is None or end_time is None:
        return []
    if together:
        return [
            {"weekday": wd, "class_level_id": None, "start_time": start_time, "end_time": end_time, "venue_id": venue_id}
            for wd in days
        ]
    override_by_level = {o["class_level_id"]: o for o in overrides}
    out = []
    for wd in days:
        for lid in level_ids:
            ov = override_by_level.get(lid)
            st, et = (ov["start_time"], ov["end_time"]) if ov else (start_time, end_time)
            out.append({"weekday": wd, "class_level_id": lid, "start_time": st, "end_time": et, "venue_id": venue_id})
    return out


def _program_schedule_view(program: Program) -> dict:
    """The design-form shape, read back from the program's actual active
    slots (kontrak kelola-pelatihan-v7.md §1): "program time = time used by
    most levels; overrides = levels that differ". Always derived from the
    slots themselves (not a separately-stored config) so this works the
    same whether the slots came from `schedule` or from the legacy raw
    `slots` path, or were inserted directly (seed/migrated dev data)."""
    if program.schedule_by_appointment:
        return {
            "days": [], "start_time": None, "end_time": None, "venue_id": None,
            "together": False, "by_appointment": True, "overrides": [], "text": "Sesuai janji",
        }
    active = [s for s in program.slots if s.is_active]
    if not active:
        return {
            "days": [], "start_time": None, "end_time": None, "venue_id": None,
            "together": False, "by_appointment": False, "overrides": [], "text": "Tanpa jadwal tetap",
        }
    days = sorted({s.weekday for s in active})
    together = any(s.class_level_id is None for s in active)
    ref_slots = [s for s in active if s.weekday == days[0]]
    time_counts: dict[tuple, int] = {}
    for s in ref_slots:
        key = (s.start_time, s.end_time)
        time_counts[key] = time_counts.get(key, 0) + 1
    major_start, major_end = max(time_counts, key=lambda k: time_counts[k])
    venue_id = ref_slots[0].venue_id
    venue_name = ref_slots[0].venue.name if ref_slots[0].venue else None
    overrides = []
    if not together:
        for s in sorted(ref_slots, key=lambda s: str(s.class_level_id)):
            if s.class_level_id is None or (s.start_time, s.end_time) == (major_start, major_end):
                continue
            overrides.append({"class_level_id": s.class_level_id, "start_time": s.start_time, "end_time": s.end_time})
    return {
        "days": days, "start_time": major_start, "end_time": major_end, "venue_id": venue_id,
        "together": together, "by_appointment": False, "overrides": overrides,
        "text": _schedule_text(days, major_start, major_end, venue_name),
    }


def _level_schedule_text(program: Program, level_id: uuid.UUID) -> str:
    """A level's own schedule text within one program: its own slots if the
    program overrides its time, else the program's combined/default slots
    (design line ~505: a level with an exception shows its own time)."""
    if program.schedule_by_appointment:
        return "Sesuai janji"
    active = [
        s for s in program.slots
        if s.is_active and (s.class_level_id == level_id or s.class_level_id is None)
    ]
    if not active:
        return "Tanpa jadwal tetap"
    own = [s for s in active if s.class_level_id == level_id] or active
    days = sorted({s.weekday for s in active})
    venue_name = own[0].venue.name if own[0].venue else None
    return _schedule_text(days, own[0].start_time, own[0].end_time, venue_name)


async def level_program_schedules(db: AsyncSession, level_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[dict]]:
    """Every active program a level is in, with that level's OWN schedule
    text (design level card "jadwal program terkait")."""
    if not level_ids:
        return {}
    rows = (
        await db.execute(
            select(Program, ProgramLevel.class_level_id)
            .join(ProgramLevel, ProgramLevel.program_id == Program.id)
            .where(ProgramLevel.class_level_id.in_(level_ids), Program.is_active.is_(True))
            .order_by(Program.order_index, Program.name)
        )
    ).all()
    out: dict[uuid.UUID, list[dict]] = {}
    for program, level_id in rows:
        out.setdefault(level_id, []).append({
            "program_id": program.id, "program_name": program.name,
            "text": _level_schedule_text(program, level_id),
        })
    return out


async def level_program_ids(db: AsyncSession, level_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Every program (active or not) a level currently belongs to — the
    design Level form's "Program" toggles state."""
    if not level_ids:
        return {}
    rows = (
        await db.execute(
            select(ProgramLevel.class_level_id, ProgramLevel.program_id)
            .where(ProgramLevel.class_level_id.in_(level_ids))
        )
    ).all()
    out: dict[uuid.UUID, list[uuid.UUID]] = {}
    for level_id, program_id in rows:
        out.setdefault(level_id, []).append(program_id)
    return out


async def _regenerate_program_slots_for_levels(db: AsyncSession, program: Program) -> None:
    """Recompute `program.slots` for `program.levels` as they stand right
    now, following the program's CURRENT schedule (read back from its
    active slots) — used when a level is added to/removed from a program
    from the Level side's "Program" toggles (kontrak kelola-pelatihan-v7.md
    §1, owner decision 24 Des 2026: slots follow either direction of the
    toggle automatically, under the same §0 safety rules)."""
    view = _program_schedule_view(program)
    desired = _slots_from_schedule(
        view["days"], view["start_time"], view["end_time"], view["venue_id"],
        view["together"], view["by_appointment"], view["overrides"],
        [lv.id for lv in program.levels],
    )
    await _apply_slots_safely(db, program, desired)


async def _cancel_future_unopened_sessions(db: AsyncSession, slot_id: uuid.UUID, today: date) -> None:
    rows = (
        await db.execute(
            select(TrainingSession).where(
                TrainingSession.program_slot_id == slot_id, TrainingSession.date >= today,
                TrainingSession.status == "terjadwal", TrainingSession.roster_opened_at.is_(None),
            )
        )
    ).scalars().all()
    for r in rows:
        await db.delete(r)


async def _update_future_unopened_sessions(
    db: AsyncSession, slot_id: uuid.UUID, today: date, start_time: time, end_time: time, venue_id,
) -> None:
    rows = (
        await db.execute(
            select(TrainingSession).where(
                TrainingSession.program_slot_id == slot_id, TrainingSession.date >= today,
                TrainingSession.status == "terjadwal", TrainingSession.roster_opened_at.is_(None),
            )
        )
    ).scalars().all()
    for r in rows:
        r.start_time, r.end_time, r.venue_id = start_time, end_time, venue_id


async def _apply_slots_safely(db: AsyncSession, program: Program, desired: list[dict]) -> None:
    """Upsert `program.slots` in place, matched by (weekday, class_level_id)
    — never a blind replace (kontrak kelola-pelatihan-v7.md §0: a slot
    dropped from the schedule that already generated sessions is
    deactivated, not deleted, since training_sessions.program_slot_id is
    ondelete=RESTRICT; one with no sessions yet is deleted outright). A key
    that stays gets start/end/venue updated in place, and so does every one
    of its future sessions that is still unopened and `terjadwal` — a
    session already opened, sent, or diliburkan is never touched.
    """
    today = club_today()
    existing = {(s.weekday, s.class_level_id): s for s in program.all_slots}
    desired_keys = {(d["weekday"], d["class_level_id"]) for d in desired}

    if existing:
        # Lock every slot this edit might touch before deciding anything —
        # a consistent order (by id) so two edits racing for the same
        # program's slots, or an edit racing `ensure_week`'s per-slot
        # recheck below, can never deadlock each other (review M2).
        await db.execute(
            select(ProgramSlot.id)
            .where(ProgramSlot.id.in_([s.id for s in existing.values()]))
            .order_by(ProgramSlot.id)
            .with_for_update()
        )
    for key, slot in list(existing.items()):
        if key in desired_keys:
            continue
        has_sessions = (
            await db.execute(
                select(func.count()).select_from(TrainingSession)
                .where(TrainingSession.program_slot_id == slot.id)
            )
        ).scalar_one()
        if has_sessions:
            slot.is_active = False
            await _cancel_future_unopened_sessions(db, slot.id, today)
        else:
            # cascade="all, delete-orphan" on Program.all_slots deletes it
            # once it drops out of the collection — no explicit db.delete
            # needed. (Program.slots is the view-only active-only one;
            # mutate `all_slots`, the relationship that actually owns it.)
            program.all_slots.remove(slot)

    for d in desired:
        key = (d["weekday"], d["class_level_id"])
        slot = existing.get(key)
        if slot is not None:
            changed = (slot.start_time, slot.end_time, slot.venue_id) != (
                d["start_time"], d["end_time"], d["venue_id"]
            )
            slot.start_time, slot.end_time, slot.venue_id = d["start_time"], d["end_time"], d["venue_id"]
            if not slot.is_active:
                slot.is_active = True
            if changed:
                await _update_future_unopened_sessions(
                    db, slot.id, today, d["start_time"], d["end_time"], d["venue_id"]
                )
        else:
            program.all_slots.append(ProgramSlot(
                id=uuid.uuid4(), weekday=d["weekday"], class_level_id=d["class_level_id"],
                start_time=d["start_time"], end_time=d["end_time"], venue_id=d["venue_id"], is_active=True,
            ))
    await db.flush()


async def _resolve_schedule(db, schedule, level_ids: list[uuid.UUID], current: list[ProgramSlot]) -> list[dict]:
    await _check_slot_refs(
        db, Venue,
        {schedule.venue_id} if schedule.venue_id else set(),
        {s.venue_id for s in current if s.venue_id},
        "tempat",
    )
    return _slots_from_schedule(
        schedule.days, schedule.start_time, schedule.end_time, schedule.venue_id,
        schedule.together, schedule.by_appointment, _overrides_as_dicts(schedule.overrides), level_ids,
    )


async def create_program(db: AsyncSession, payload) -> Program:
    name = payload.name.strip()
    await _assert_name_free(db, Program, name)
    row = Program(order_index=await _next_order(db, Program))
    _apply(row, payload, set(payload.model_fields_set) | {"name"}, skip=("slots", "level_ids", "schedule"))

    # Keuangan Tahap 1 — Tarif (kontrak tarif.md, owner fix): derived from
    # `kind` only when the caller did not say so explicitly — "regular" and
    # "private" are billed monthly by default, "seasonal"/"event" (Fun
    # Holiday, Street Rolling) are per-participant fees instead.
    if "billed_monthly" not in payload.model_fields_set:
        row.billed_monthly = row.kind in ("regular", "private")

    # "Privat" (kontrak §M4): always "Sesuai janji" unless the caller sends
    # its own schedule/slots explicitly — nobody picks fixed days for it in
    # the design, and a brand-new Privat program must not silently inherit
    # whatever `slots` default happened to come through.
    schedule = payload.schedule
    if schedule is None and payload.kind == "private" and "slots" not in payload.model_fields_set:
        schedule = ScheduleIn(by_appointment=True)

    if schedule is not None:
        levels = await _validated_levels(db, payload.level_ids, set())
        row.levels = levels
        desired = await _resolve_schedule(db, schedule, [lv.id for lv in levels], [])
        row.schedule_by_appointment = schedule.by_appointment
    else:
        slots_in = payload.slots or []
        levels = await _program_levels(db, payload.level_ids, slots_in, set())
        row.levels = levels
        await _check_slot_refs(db, Venue, {s.venue_id for s in slots_in if s.venue_id}, set(), "tempat")
        desired = [s.model_dump() for s in slots_in]

    db.add(row)
    await _apply_slots_safely(db, row, desired)

    await _commit(db, Program, name)
    return await _reload(db, Program, row.id)


async def _get_program_for_update(db: AsyncSession, row_id: uuid.UUID) -> Program:
    """Lock the program row for the whole schedule/level-membership edit
    (review M2) — two PATCHes of the same program (or a level join/leave
    touching it from the Level side) must serialize, not interleave their
    read-decide-write of `program.slots`."""
    row = (
        await db.execute(select(Program).where(Program.id == row_id).with_for_update())
    ).scalar_one_or_none()
    if row is None:
        raise AppException(code="NOT_FOUND", message="Program tidak ditemukan", status_code=404)
    return row


async def update_program(db: AsyncSession, row_id: uuid.UUID, payload) -> Program:
    row = await _get_program_for_update(db, row_id)
    fields = set(payload.model_fields_set)
    if payload.name is not None and payload.name.strip().lower() != row.name.lower():
        await _assert_name_free(db, Program, payload.name.strip(), exclude=row.id)
    current_level_ids = {lv.id for lv in row.levels}

    # "Privat" (kontrak §M4): switching kind to private with no schedule/
    # slots of its own in the same request clears whatever schedule the
    # program used to have, same reasoning as create_program above.
    schedule = payload.schedule
    effective_kind = payload.kind if payload.kind is not None else row.kind
    if (
        schedule is None and payload.slots is None and effective_kind == "private"
        and effective_kind != row.kind
    ):
        schedule = ScheduleIn(by_appointment=True)

    levels = None
    desired: list[dict] | None = None
    by_appointment: bool | None = None
    if schedule is not None:
        level_ids = payload.level_ids if payload.level_ids is not None else list(current_level_ids)
        levels = await _validated_levels(db, level_ids, current_level_ids)
        desired = await _resolve_schedule(db, schedule, [lv.id for lv in levels], row.all_slots)
        by_appointment = schedule.by_appointment
    elif payload.slots is not None or payload.level_ids is not None:
        # Legacy raw-`slots` path (back-compat): either side may change, and
        # the pair is checked together as it will be saved — a slot kept
        # for a level that is being dropped from `level_ids` is refused,
        # same as before this feature (programs saved through `schedule`
        # instead get the "slots follow the level list automatically" rule
        # from kontrak kelola-pelatihan-v7.md §1, since there the backend
        # — not the caller — owns which level each slot belongs to).
        level_ids = payload.level_ids if payload.level_ids is not None else list(current_level_ids)
        slots_for_check = payload.slots if payload.slots is not None else row.all_slots
        levels = await _program_levels(db, level_ids, slots_for_check, current_level_ids)
        if payload.slots is not None:
            await _check_slot_refs(
                db, Venue, {s.venue_id for s in payload.slots if s.venue_id},
                {s.venue_id for s in row.all_slots if s.venue_id}, "tempat",
            )
            desired = [s.model_dump() for s in payload.slots]

    _apply(row, payload, fields, skip=("slots", "level_ids", "schedule"))
    if levels is not None:
        row.levels = levels
    if by_appointment is not None:
        row.schedule_by_appointment = by_appointment
    if desired is not None:
        await _apply_slots_safely(db, row, desired)
    await _commit(db, Program, row.name)
    return await _reload(db, Program, row_id)


def program_out(row: Program) -> dict:
    data = {c.key: getattr(row, c.key) for c in Program.__table__.columns}
    data["used"] = getattr(row, "used", 0)
    data["level_ids"] = [lv.id for lv in row.levels]
    data["slots"] = row.all_slots
    view = _program_schedule_view(row)
    data["schedule"] = view
    data["schedule_text"] = view["text"]
    return data


def level_out(
    row: ClassLevel, member_count: int = 0, program_schedules: list[dict] | None = None,
    program_ids: list[uuid.UUID] | None = None,
) -> dict:
    data = {c.key: getattr(row, c.key) for c in ClassLevel.__table__.columns}
    data["used"] = getattr(row, "used", 0)
    data["discipline_ids"] = [d.id for d in row.disciplines]
    data["coaches"] = [{"id": c.id, "name": c.user.name} for c in row.coaches]
    data["member_count"] = member_count
    data["program_schedules"] = program_schedules or []
    data["program_ids"] = program_ids or []
    return data
