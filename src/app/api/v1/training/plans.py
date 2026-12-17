"""Pelatihan studio (PRD F-33): monthly training plans per class level.

Rules:
- One plan per (class level, program, month).
- The program must take the class. A new plan gets one session per slot of
  the program that meets the class on each date of the month, with the
  class's lead coach on duty.
- Saving replaces the sessions as the studio holds them. Editing a published
  plan makes it a draft again.
- Publishing needs at least one session with materials, a coach on every
  session with materials, and no session longer than its time.
"""
import calendar
import uuid
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumMaterial
from app.models.plan import PlanItem, PlanSession, TrainingPlan
from app.models.training import ClassLevel, Program, TrainingDiscipline, Venue
from app.models.user import User


def _error(code: str, message: str, status: int) -> AppException:
    return AppException(code=code, message=message, status_code=status)


def _first_of(month: date) -> date:
    return month.replace(day=1)


def _minutes(session) -> int:
    start = session.start_time.hour * 60 + session.start_time.minute
    end = session.end_time.hour * 60 + session.end_time.minute
    return end - start


async def _level_and_program(db: AsyncSession, level_id: uuid.UUID, program_id: uuid.UUID):
    level = await db.get(ClassLevel, level_id)
    if level is None:
        raise _error("VALIDATION_ERROR", "Level tidak ditemukan", 422)
    # Fresh, with slots and levels loaded: an async session cannot lazy-load.
    program = (
        await db.execute(
            select(Program).where(Program.id == program_id)
            .options(selectinload(Program.slots), selectinload(Program.levels))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if program is None:
        raise _error("VALIDATION_ERROR", "Program tidak ditemukan", 422)
    if program.levels and level.id not in {lv.id for lv in program.levels}:
        raise _error("VALIDATION_ERROR", f"Program {program.name} tidak diikuti level {level.name}", 422)
    return level, program


def slot_sessions(program: Program, level: ClassLevel, month: date) -> list[dict]:
    """The sessions the program's slots give this class in the month."""
    first = _first_of(month)
    days = calendar.monthrange(first.year, first.month)[1]
    out = []
    for day in range(1, days + 1):
        d = first.replace(day=day)
        for slot in program.slots:
            if slot.weekday == d.weekday() and slot.class_level_id in (None, level.id):
                out.append({"date": d, "start_time": slot.start_time, "end_time": slot.end_time,
                            "venue_id": slot.venue_id})
    out.sort(key=lambda s: (s["date"], s["start_time"]))
    return out


async def preview(db: AsyncSession, level_id: uuid.UUID, program_id: uuid.UUID, month: date) -> list[dict]:
    level, program = await _level_and_program(db, level_id, program_id)
    return slot_sessions(program, level, month)


async def list_plans(db: AsyncSession, month: date | None) -> list[dict]:
    query = select(TrainingPlan)
    if month is not None:
        query = query.where(TrainingPlan.month == _first_of(month))
    rows = (await db.execute(query.order_by(TrainingPlan.month))).scalars().all()
    return [
        {
            "id": p.id, "class_level_id": p.class_level_id, "program_id": p.program_id,
            "month": p.month, "discipline_id": p.discipline_id, "status": p.status,
            "sessions_total": len(p.sessions),
            "sessions_filled": sum(1 for s in p.sessions if s.items),
            "updated_at": p.updated_at,
        }
        for p in rows
    ]


async def get_plan(db: AsyncSession, plan_id: uuid.UUID) -> TrainingPlan:
    db.expire_all()  # sessions were replaced in this request
    row = (await db.execute(select(TrainingPlan).where(TrainingPlan.id == plan_id))).scalar_one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Rencana tidak ditemukan", 404)
    return row


async def _discipline(db: AsyncSession, discipline_id: uuid.UUID | None) -> None:
    if discipline_id is not None and await db.get(TrainingDiscipline, discipline_id) is None:
        raise _error("VALIDATION_ERROR", "Disiplin tidak ditemukan", 422)


async def create_plan(db: AsyncSession, payload, actor_id: uuid.UUID) -> uuid.UUID:
    level, program = await _level_and_program(db, payload.class_level_id, payload.program_id)
    await _discipline(db, payload.discipline_id)
    month = _first_of(payload.month)
    label = f"{level.name} · {program.name}"  # read now: a rollback expires them
    coaches = [await db.get(User, level.head_coach_id)] if level.head_coach_id else []
    plan = TrainingPlan(
        id=uuid.uuid4(), class_level_id=level.id, program_id=program.id, month=month,
        discipline_id=payload.discipline_id, status="draft", updated_by=actor_id,
        sessions=[
            PlanSession(id=uuid.uuid4(), coaches=[c for c in coaches if c is not None], **s)
            for s in slot_sessions(program, level, month)
        ],
    )
    db.add(plan)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_violation(exc):
            raise _error(
                "CONFLICT", f"Rencana {label} bulan ini sudah ada", 409
            ) from None
        raise
    return plan.id


async def save_plan(db: AsyncSession, plan_id: uuid.UUID, payload, actor_id: uuid.UUID) -> None:
    plan = await get_plan(db, plan_id)
    await _discipline(db, payload.discipline_id)
    month_end = plan.month.replace(day=calendar.monthrange(plan.month.year, plan.month.month)[1])

    coach_ids = {c for s in payload.sessions for c in s.coach_ids}
    coaches = {
        u.id: u
        for u in (
            await db.execute(
                select(User).join(CoachProfile, CoachProfile.user_id == User.id).where(User.id.in_(coach_ids))
            )
        ).scalars()
    } if coach_ids else {}
    if len(coaches) != len(coach_ids):
        raise _error("VALIDATION_ERROR", "Coach bertugas harus coach yang terdaftar", 422)
    material_ids = {i.material_id for s in payload.sessions for i in s.items}
    if material_ids:
        found = set((await db.execute(
            select(CurriculumMaterial.id).where(CurriculumMaterial.id.in_(material_ids))
        )).scalars())
        if found != material_ids:
            raise _error("VALIDATION_ERROR", "Ada materi yang tidak ditemukan", 422)
    venue_ids = {s.venue_id for s in payload.sessions if s.venue_id}
    if venue_ids:
        found = set((await db.execute(select(Venue.id).where(Venue.id.in_(venue_ids)))).scalars())
        if found != venue_ids:
            raise _error("VALIDATION_ERROR", "Ada tempat yang tidak ditemukan", 422)
    for s in payload.sessions:
        if not plan.month <= s.date <= month_end:
            raise _error("VALIDATION_ERROR", f"Tanggal {s.date:%d-%m-%Y} di luar bulan rencana", 422)

    plan.sessions = [
        PlanSession(
            id=uuid.uuid4(), date=s.date, start_time=s.start_time, end_time=s.end_time, venue_id=s.venue_id,
            coaches=[coaches[c] for c in dict.fromkeys(s.coach_ids)],
            items=[PlanItem(id=uuid.uuid4(), material_id=i.material_id, minutes=i.minutes, position=n)
                   for n, i in enumerate(s.items)],
        )
        for s in sorted(payload.sessions, key=lambda s: (s.date, s.start_time))
    ]
    plan.discipline_id = payload.discipline_id
    if plan.status == "published":
        plan.status = "draft"
        plan.published_at = None
    plan.updated_by = actor_id
    plan.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await db.commit()


def blocking_problems(plan: TrainingPlan) -> list[str]:
    """What stops a plan from being published (red in the review step)."""
    problems = []
    filled = [s for s in plan.sessions if s.items]
    if not filled:
        problems.append("Belum ada sesi yang berisi materi.")
    for n, s in enumerate(plan.sessions, start=1):
        if not s.items:
            continue
        if not s.coaches:
            problems.append(f"Sesi {n} ({s.date:%d-%m}) belum ada coach bertugas.")
        used = sum(i.minutes for i in s.items)
        if used > _minutes(s):
            problems.append(f"Sesi {n} ({s.date:%d-%m}): {used} menit, melebihi {_minutes(s)} menit jadwal.")
    return problems


async def publish_plan(db: AsyncSession, plan_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    plan = await get_plan(db, plan_id)
    problems = blocking_problems(plan)
    if problems:
        raise _error("PLAN_NOT_READY", " ".join(problems), 422)
    plan.status = "published"
    plan.published_at = datetime.now(UTC).replace(tzinfo=None)
    plan.updated_by = actor_id
    await db.commit()


async def delete_plan(db: AsyncSession, plan_id: uuid.UUID) -> None:
    plan = await get_plan(db, plan_id)
    if plan.status == "published":
        raise _error("CONFLICT", "Rencana yang sudah terbit tidak bisa dihapus.", 409)
    await db.delete(plan)
    await db.commit()
