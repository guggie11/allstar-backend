"""Sesi latihan (4.4) + Dashboard coach (4.1), Tahap 1 — service layer
(kontrak sesi-latihan.md).

Sessions are generated lazily from ProgramSlot, one per (slot, date); a
PUBLISHED Pelatihan studio plan session supplies materials when its date
(and start_time) matches, otherwise the session has none and
attendance/notes still work.

Choices made where the contract leaves room (documented in the final
report too):
- Assigned coaches = the matching plan session's coaches if it has one,
  else the roster level(s)' class_level_coaches — PLUS, always, coaches
  whose "level yang didampingi" covers the roster level(s).
- "Materials marked for scoring" = every material listed on the matched
  plan session (PlanItem); there is no separate "dinilai" flag in the
  existing schema to key off instead.
- A concurrent same-cell score write is last-write-wins (contract
  §Concurrency note), implemented as upsert-by-select-then-update with the
  unique constraint as the real guarantee under a SAVEPOINT.
- The roster snapshot (`_roster`) reflects active membership AT THE TIME
  the session is first opened, not membership as of `session.date` — a
  session opened late (e.g. the dashboard's "today" catching up on a
  skipped week) rosters whoever is active right now, not who was active
  back on that date.
"""
import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.registration.service import CLUB_TZ, club_today
from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.coach import CoachAssistedLevel, CoachProfile
from app.models.curriculum import CurriculumMaterial
from app.models.notification import Notification
from app.models.plan import PlanItem, PlanSessionCoach, TrainingPlan
from app.models.rbac import Permission, Role, RolePermission, UserRole
from app.models.registration import Athlete, RegistrantProfile
from app.models.session import (
    OPEN_STATUSES,
    PRESENT_STATUSES,
    SessionAttendance,
    SessionEvent,
    SessionScore,
    TrainingSession,
    TrainingSessionCoach,
)
from app.models.training import ClassLevel, ClassLevelCoach, Program, ProgramSlot
from app.models.user import User

#: contract decision 3: 24h after SEND, assigned coaches may still edit.
EDIT_WINDOW = timedelta(hours=24)
#: design "Check-in dibuka 60 menit sebelum sesi": the window before a
#: session's start that check-in (and every other on-duty action) opens.
CHECKIN_WINDOW = timedelta(minutes=60)
#: Dashboard coach Tahap 2 §3: "Kirim pengingat" is once per session per
#: 30 minutes, tracked via the latest `session_events` row of kind "remind"
#: (no new table — contract allows a migration only if nothing existing fits).
REMIND_COOLDOWN = timedelta(minutes=30)
#: Indonesian weekday names, Monday-first (date.weekday()'s own order).
_WEEKDAY_NAMES_ID = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")


def _error(code: str, message: str, status: int, details: list[str] | None = None) -> AppException:
    return AppException(code=code, message=message, status_code=status, details=details)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


# ── Permissions / actor helpers ──────────────────────────────────────────────

async def _has_permission(db: AsyncSession, user_id: uuid.UUID, slug: str) -> bool:
    roles = (
        await db.execute(
            select(Role).join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user_id, Role.is_active.is_(True))
        )
    ).scalars().all()
    if any(r.slug == "super-admin" for r in roles):
        return True
    row = (
        await db.execute(
            select(Permission.id)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .join(Role, Role.id == RolePermission.role_id)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user_id, Permission.slug == slug)
        )
    ).first()
    return row is not None


async def _actor_coach_profile_id(db: AsyncSession, user_id: uuid.UUID) -> uuid.UUID | None:
    return (
        await db.execute(select(CoachProfile.id).where(CoachProfile.user_id == user_id))
    ).scalar_one_or_none()


# ── Generation (contract decision 1) ─────────────────────────────────────────

async def _plan_session_lookup(
    db: AsyncSession, keys: set[tuple[uuid.UUID, uuid.UUID, date]],
) -> dict[tuple[uuid.UUID, uuid.UUID, date, date, object], uuid.UUID]:
    """Bulk version of the single-session plan match: one query for every
    (class_level_id, program_id, month) a missing session might need,
    keyed in Python afterwards by (level, program, month, date,
    start_time) -> plan_session_id.

    The three `IN` filters are a cross product, so a plan for a
    (level, program, month) combo nobody asked for can still come back
    (e.g. level A asked with month M1, level A also has an unrelated plan
    for month M2 that matches program/month independently) — `keys` is
    checked again in Python to drop anything not actually requested.
    """
    if not keys:
        return {}
    level_ids = {k[0] for k in keys}
    program_ids = {k[1] for k in keys}
    months = {k[2] for k in keys}
    plans = (
        await db.execute(
            select(TrainingPlan).where(
                TrainingPlan.class_level_id.in_(level_ids),
                TrainingPlan.program_id.in_(program_ids),
                TrainingPlan.month.in_(months),
                TrainingPlan.status == "published",
            )
        )
    ).scalars().all()
    lookup: dict[tuple, uuid.UUID] = {}
    for plan in plans:
        pkey = (plan.class_level_id, plan.program_id, plan.month)
        if pkey not in keys:
            continue
        for ps in plan.sessions:
            lookup[(plan.class_level_id, plan.program_id, plan.month, ps.date, ps.start_time)] = ps.id
    return lookup


async def ensure_week(db: AsyncSession, monday: date) -> None:
    """Generate every missing session for [monday, monday+6] (idempotent,
    concurrency-safe: a clash on the unique (slot, date) constraint means
    another request already generated it — the desired state either way).

    Bulk, not one query per (slot, day) + one plan lookup per new session:
    one query for the week's existing (slot, date) pairs decides what is
    missing, and — only if anything actually is — one more query fetches
    every published plan a missing session might match, matched in Python.
    A week that is already fully generated (the common case: week_list and
    the dashboard call this on every request) costs exactly two queries
    total, not one per slot.
    """
    week_end = monday + timedelta(days=6)
    slots = (
        await db.execute(
            select(ProgramSlot).join(Program, Program.id == ProgramSlot.program_id)
            .where(Program.is_active.is_(True), ProgramSlot.is_active.is_(True))
        )
    ).scalars().all()

    candidates: list[tuple[ProgramSlot, date]] = []
    for slot in slots:
        for offset in range(7):
            d = monday + timedelta(days=offset)
            if slot.weekday == d.weekday():
                candidates.append((slot, d))
    if not candidates:
        return

    slot_ids = {slot.id for slot, _ in candidates}
    existing_pairs = set(
        (
            await db.execute(
                select(TrainingSession.program_slot_id, TrainingSession.date).where(
                    TrainingSession.program_slot_id.in_(slot_ids),
                    TrainingSession.date >= monday, TrainingSession.date <= week_end,
                )
            )
        ).all()
    )
    missing = [(slot, d) for slot, d in candidates if (slot.id, d) not in existing_pairs]
    if not missing:
        return

    # Consistent lock order, Program before Slot (review M2): a schedule
    # edit (`_apply_slots_safely`) always locks the program row before any
    # of its slot rows; inserting a session here implicitly takes a lock
    # on its program_id FK too (Postgres checks referential integrity),
    # so taking that same Program lock explicitly, and first, here avoids
    # a deadlock against a concurrent edit doing Program-then-Slot while
    # this function did Slot-then-(implicit)Program.
    program_ids = sorted({slot.program_id for slot, _ in missing})
    await db.execute(
        select(Program.id).where(Program.id.in_(program_ids)).order_by(Program.id).with_for_update()
    )

    plan_keys = {
        (slot.class_level_id, slot.program_id, d.replace(day=1))
        for slot, d in missing if slot.class_level_id is not None
    }
    plan_lookup = await _plan_session_lookup(db, plan_keys)

    # Consistent lock order (by slot id): two ensure_week calls racing over
    # overlapping weeks, or this against a program schedule edit (which
    # locks the same slot rows in the same order in `_apply_slots_safely`),
    # always acquire their row locks in the same relative order —
    # serialized, never deadlocked.
    for slot, d in sorted(missing, key=lambda pair: pair[0].id):
        # Freshly re-check is_active right before inserting, inside the
        # same lock: a slot deactivated by a concurrent schedule edit after
        # the bulk read above (but before this point) must not get a new
        # session created for it (kontrak kelola-pelatihan-v7.md §M2 — the
        # original bug this closes: `slots` above is a snapshot that can go
        # stale while this loop runs).
        still_active = (
            await db.execute(
                select(ProgramSlot.is_active).where(ProgramSlot.id == slot.id).with_for_update()
            )
        ).scalar_one_or_none()
        if not still_active:
            continue
        plan_session_id = None
        if slot.class_level_id is not None:
            plan_session_id = plan_lookup.get(
                (slot.class_level_id, slot.program_id, d.replace(day=1), d, slot.start_time)
            )
        session = TrainingSession(
            id=uuid.uuid4(), program_slot_id=slot.id, date=d, class_level_id=slot.class_level_id,
            program_id=slot.program_id, start_time=slot.start_time, end_time=slot.end_time,
            venue_id=slot.venue_id, plan_session_id=plan_session_id, status="terjadwal",
        )
        try:
            async with db.begin_nested():
                db.add(session)
                await db.flush()
        except IntegrityError as exc:
            if not is_unique_violation(exc):
                raise
    await db.commit()


# ── Roster / assignment (contract decisions 1-2, 4) ──────────────────────────

async def _roster(db: AsyncSession, session: TrainingSession) -> list[Athlete]:
    """Active members of the session's level/program, read live.

    Deliberately NOT "active as of session.date": called only at the
    moment the session is opened/started or re-opened for a late-joiner
    check (contract decision 2), this always reads the CURRENT status. A
    session generated for a past date, opened only today, gets today's
    roster — someone who went on cuti since then is excluded even though
    they were active back on session.date (see
    test_roster_snapshot_uses_status_at_open_time_not_session_date).
    """
    stmt = select(Athlete).where(Athlete.status == "active", Athlete.program_id == session.program_id)
    if session.class_level_id is not None:
        stmt = stmt.where(Athlete.level_id == session.class_level_id)
    return list((await db.execute(stmt.order_by(Athlete.name))).scalars().all())


async def _roster_level_ids(db: AsyncSession, session: TrainingSession) -> set[uuid.UUID]:
    if session.class_level_id is not None:
        return {session.class_level_id}
    rows = (
        await db.execute(
            select(Athlete.level_id).where(
                Athlete.status == "active", Athlete.program_id == session.program_id,
                Athlete.level_id.is_not(None),
            ).distinct()
        )
    ).scalars().all()
    return set(rows)


async def _assigned_coach_ids(db: AsyncSession, session: TrainingSession) -> set[uuid.UUID]:
    """Coach profile ids allowed to act on this session (contract decision 4)."""
    level_ids = await _roster_level_ids(db, session)
    out: set[uuid.UUID] = set()
    if session.plan_session_id is not None:
        user_ids = (
            await db.execute(
                select(PlanSessionCoach.user_id).where(PlanSessionCoach.session_id == session.plan_session_id)
            )
        ).scalars().all()
        if user_ids:
            out |= set(
                (await db.execute(select(CoachProfile.id).where(CoachProfile.user_id.in_(user_ids)))).scalars()
            )
    if not out and level_ids:
        out |= set(
            (
                await db.execute(
                    select(ClassLevelCoach.coach_profile_id).where(ClassLevelCoach.class_level_id.in_(level_ids))
                )
            ).scalars()
        )
    if level_ids:
        out |= set(
            (
                await db.execute(
                    select(CoachAssistedLevel.coach_id).where(CoachAssistedLevel.class_level_id.in_(level_ids))
                )
            ).scalars()
        )
    return out


async def _assigned_coach_ids_bulk(
    db: AsyncSession, sessions: list[TrainingSession],
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Same rule as `_assigned_coach_ids`, batched for a whole list of
    sessions (week_list, coach_dashboard): a handful of queries total
    instead of one call's worth per session (N+1 fixed per review)."""
    if not sessions:
        return {}

    # Roster level(s) per session: specific-level sessions already know
    # theirs; all-level sessions need one shared lookup of each distinct
    # (program, level) with an active member, keyed by program.
    level_ids_by_session: dict[uuid.UUID, set[uuid.UUID]] = {}
    all_level_programs = {s.program_id for s in sessions if s.class_level_id is None}
    program_to_levels: dict[uuid.UUID, set[uuid.UUID]] = {}
    if all_level_programs:
        rows = (
            await db.execute(
                select(Athlete.program_id, Athlete.level_id).where(
                    Athlete.status == "active", Athlete.program_id.in_(all_level_programs),
                    Athlete.level_id.is_not(None),
                ).distinct()
            )
        ).all()
        for program_id, level_id in rows:
            program_to_levels.setdefault(program_id, set()).add(level_id)
    for s in sessions:
        if s.class_level_id is not None:
            level_ids_by_session[s.id] = {s.class_level_id}
        else:
            level_ids_by_session[s.id] = program_to_levels.get(s.program_id, set())

    all_level_ids = set().union(*level_ids_by_session.values()) if level_ids_by_session else set()

    # Plan-session coaches, keyed by the matched plan session.
    plan_session_ids = {s.plan_session_id for s in sessions if s.plan_session_id is not None}
    plan_to_coaches: dict[uuid.UUID, set[uuid.UUID]] = {}
    if plan_session_ids:
        rows = (
            await db.execute(
                select(PlanSessionCoach.session_id, PlanSessionCoach.user_id).where(
                    PlanSessionCoach.session_id.in_(plan_session_ids)
                )
            )
        ).all()
        plan_to_users: dict[uuid.UUID, set[uuid.UUID]] = {}
        all_user_ids: set[uuid.UUID] = set()
        for plan_session_id, user_id in rows:
            plan_to_users.setdefault(plan_session_id, set()).add(user_id)
            all_user_ids.add(user_id)
        if all_user_ids:
            coach_rows = (
                await db.execute(select(CoachProfile.id, CoachProfile.user_id).where(CoachProfile.user_id.in_(all_user_ids)))
            ).all()
            user_to_coach = {user_id: coach_id for coach_id, user_id in coach_rows}
            for plan_session_id, user_ids in plan_to_users.items():
                plan_to_coaches[plan_session_id] = {
                    user_to_coach[u] for u in user_ids if u in user_to_coach
                }

    # class_level_coaches and assisted-levels, keyed by level.
    level_to_coaches: dict[uuid.UUID, set[uuid.UUID]] = {}
    level_to_assistants: dict[uuid.UUID, set[uuid.UUID]] = {}
    if all_level_ids:
        rows = (
            await db.execute(
                select(ClassLevelCoach.class_level_id, ClassLevelCoach.coach_profile_id).where(
                    ClassLevelCoach.class_level_id.in_(all_level_ids)
                )
            )
        ).all()
        for level_id, coach_id in rows:
            level_to_coaches.setdefault(level_id, set()).add(coach_id)
        rows = (
            await db.execute(
                select(CoachAssistedLevel.class_level_id, CoachAssistedLevel.coach_id).where(
                    CoachAssistedLevel.class_level_id.in_(all_level_ids)
                )
            )
        ).all()
        for level_id, coach_id in rows:
            level_to_assistants.setdefault(level_id, set()).add(coach_id)

    result: dict[uuid.UUID, set[uuid.UUID]] = {}
    for s in sessions:
        level_ids = level_ids_by_session[s.id]
        out: set[uuid.UUID] = set()
        if s.plan_session_id is not None:
            out |= plan_to_coaches.get(s.plan_session_id, set())
        if not out:
            for lvl in level_ids:
                out |= level_to_coaches.get(lvl, set())
        for lvl in level_ids:
            out |= level_to_assistants.get(lvl, set())
        result[s.id] = out
    return result


async def _get_session_for_actor(
    db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID,
) -> tuple[TrainingSession, bool, set[uuid.UUID], uuid.UUID | None, bool]:
    """Row-level rule (contract §Permissions): a coach without
    sessions.manage only sees/edits sessions they are assigned to.
    """
    session = await db.get(TrainingSession, session_id)
    if session is None:
        raise _error("NOT_FOUND", "Sesi tidak ditemukan", 404)
    assigned = await _assigned_coach_ids(db, session)
    can_manage = await _has_permission(db, user_id, "sessions.manage")
    coach_profile_id = await _actor_coach_profile_id(db, user_id)
    is_assigned = coach_profile_id is not None and coach_profile_id in assigned
    if not can_manage and not is_assigned:
        raise _error("NOT_FOUND", "Sesi tidak ditemukan", 404)
    return session, can_manage, assigned, coach_profile_id, is_assigned


# ── Open / snapshot (contract decision 2) ────────────────────────────────────

async def _ensure_opened(db: AsyncSession, session: TrainingSession, assigned: set[uuid.UUID]) -> None:
    if session.status not in OPEN_STATUSES:
        return
    if session.roster_opened_at is None:
        roster = await _roster(db, session)
        # A family RSVP / izin (Jadwal latihan) may already have created a
        # row for some athletes before the coach opened the roster — insert
        # only the missing ones (unique session_id+athlete_id).
        pre_existing = set(
            (await db.execute(select(SessionAttendance.athlete_id).where(SessionAttendance.session_id == session.id)))
            .scalars()
        )
        for a in roster:
            if a.id not in pre_existing:
                db.add(SessionAttendance(id=uuid.uuid4(), session_id=session.id, athlete_id=a.id, status="belum"))
        for cid in assigned:
            db.add(TrainingSessionCoach(session_id=session.id, coach_profile_id=cid))
        session.roster_opened_at = _now()
        if session.status == "terjadwal":
            session.status = "berlangsung"
        await db.flush()
        return
    # Late-joining active members (contract decision 2) + newly assigned coaches.
    roster = await _roster(db, session)
    existing_ids = set(
        (await db.execute(select(SessionAttendance.athlete_id).where(SessionAttendance.session_id == session.id)))
        .scalars()
    )
    for a in roster:
        if a.id not in existing_ids:
            db.add(SessionAttendance(id=uuid.uuid4(), session_id=session.id, athlete_id=a.id, status="belum"))
    existing_coach_ids = set(
        (
            await db.execute(
                select(TrainingSessionCoach.coach_profile_id).where(TrainingSessionCoach.session_id == session.id)
            )
        ).scalars()
    )
    for cid in assigned - existing_coach_ids:
        db.add(TrainingSessionCoach(session_id=session.id, coach_profile_id=cid))
    await db.flush()


# ── Lock window (contract decision 3) ────────────────────────────────────────

def editable_until(session: TrainingSession) -> datetime | None:
    return session.sent_at + EDIT_WINDOW if session.sent_at else None


def opens_at(session: TrainingSession) -> datetime:
    """Check-in opens 60 minutes before the session's start, in CLUB TIME
    (WIB) — a UTC server clock must not shift the boundary by the WIB
    offset. Returned as the naive-UTC shape every other datetime here uses.
    """
    local_start = datetime.combine(session.date, session.start_time, tzinfo=CLUB_TZ)
    return (local_start - CHECKIN_WINDOW).astimezone(UTC).replace(tzinfo=None)


def is_locked(session: TrainingSession, now: datetime) -> bool:
    if session.status == "diliburkan":
        return True
    if session.status != "terkirim":
        return False
    until = editable_until(session)
    return until is not None and now > until


def session_start_utc(session: TrainingSession) -> datetime:
    """The session's actual start, in club time (WIB), as the naive-UTC
    shape every other datetime here uses — NOT `opens_at` (60 minutes
    earlier): this is "the session has started", the boundary `remind`
    uses (contract §3 "for a session that has not started yet")."""
    local_start = datetime.combine(session.date, session.start_time, tzinfo=CLUB_TZ)
    return local_start.astimezone(UTC).replace(tzinfo=None)


def _check_open_window(session: TrainingSession) -> None:
    """Before the session is opened (contract: check-in window), every
    on-duty action is refused — not just check-in itself. Once opened
    (`roster_opened_at` set) this never re-fires, even if clocks disagree
    about whether "now" is still before the original opens_at.
    """
    if session.roster_opened_at is None and _now() < opens_at(session):
        raise _error(
            "SESSION_NOT_OPEN", "Check-in dibuka 60 menit sebelum sesi dimulai.", 409
        )


def _check_editable(session: TrainingSession) -> None:
    if session.status == "diliburkan":
        raise _error("SESSION_CANCELLED", "Sesi ini diliburkan.", 409)
    if is_locked(session, _now()):
        raise _error(
            "SESSION_LOCKED", "Sesi sudah dikunci (lebih dari 24 jam setelah laporan dikirim).", 409
        )


def _record_event(
    db: AsyncSession, session_id: uuid.UUID, by_user_id: uuid.UUID | None, kind: str,
    field: str | None, from_value, to_value,
) -> None:
    db.add(SessionEvent(
        id=uuid.uuid4(), session_id=session_id, by_user_id=by_user_id, kind=kind, field=field,
        from_value=str(from_value) if from_value is not None else None,
        to_value=str(to_value) if to_value is not None else None,
        at=_now(),
    ))


def _maybe_record_post_send_event(
    db: AsyncSession, session: TrainingSession, by_user_id: uuid.UUID | None, kind: str,
    field: str, before, after,
) -> None:
    """Every edit after SEND is recorded (contract decision 3); pre-send
    edits are not — session_events is the SENT report's audit trail."""
    if session.status == "terkirim" and before != after:
        _record_event(db, session.id, by_user_id, kind, field, before, after)


# ── Family notifications ─────────────────────────────────────────────────────

async def _family_ids_for_athlete(db: AsyncSession, athlete: Athlete) -> set[uuid.UUID]:
    if athlete.is_self:
        return {athlete.account_id}
    root = athlete.account_id
    linked = (
        await db.execute(select(RegistrantProfile.user_id).where(RegistrantProfile.family_owner_id == root))
    ).scalars().all()
    return {root, *linked}


async def _notify_incident(db: AsyncSession, session: TrainingSession, actor_id: uuid.UUID) -> None:
    rows = (
        await db.execute(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(Role.slug.in_(("head-coach", "super-admin")), User.status == "active", User.deleted_at.is_(None))
        )
    ).scalars().all()
    level_name = session.class_level.name if session.class_level else "Semua level"
    message = (session.incident_note or "Insiden dilaporkan.")[:400]
    for u in rows:
        db.add(Notification(
            id=uuid.uuid4(), user_id=u.id, title=f"Insiden di sesi {level_name} ({session.date:%d-%m-%Y})",
            message=message, type="warning", link=f"/sesi-latihan?sesi={session.id}",
        ))


# ── Check-in / izin ───────────────────────────────────────────────────────────

async def _attendance_row(db: AsyncSession, session_id: uuid.UUID, athlete_id: uuid.UUID) -> SessionAttendance:
    row = (
        await db.execute(
            select(SessionAttendance).where(
                SessionAttendance.session_id == session_id, SessionAttendance.athlete_id == athlete_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Atlet tidak ada di roster sesi ini.", 404)
    return row


async def _assigned_guard(
    db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID,
) -> tuple[TrainingSession, set[uuid.UUID]]:
    session, _can_manage, assigned, _cpid, is_assigned = await _get_session_for_actor(db, session_id, user_id)
    if not is_assigned:
        raise _error("FORBIDDEN", "Anda tidak bertugas di sesi ini.", 403)
    _check_open_window(session)
    _check_editable(session)
    return session, assigned


async def checkin(db: AsyncSession, session_id: uuid.UUID, athlete_id: uuid.UUID, user_id: uuid.UUID, status: str) -> None:
    session, assigned = await _assigned_guard(db, session_id, user_id)
    await _ensure_opened(db, session, assigned)
    att = await _attendance_row(db, session.id, athlete_id)
    before = att.status
    att.status = status
    att.checked_in_at = _now()
    att.checked_in_by = user_id
    att.izin_reason = None
    att.izin_by_family = False
    _maybe_record_post_send_event(db, session, user_id, "checkin", "status", before, status)
    await db.commit()


async def undo_checkin(db: AsyncSession, session_id: uuid.UUID, athlete_id: uuid.UUID, user_id: uuid.UUID) -> None:
    session, assigned = await _assigned_guard(db, session_id, user_id)
    await _ensure_opened(db, session, assigned)
    att = await _attendance_row(db, session.id, athlete_id)
    before = att.status
    if before == "belum":
        return
    att.status = "belum"
    att.checked_in_at = None
    att.checked_in_by = None
    att.izin_reason = None
    att.izin_by_family = False
    _maybe_record_post_send_event(db, session, user_id, "undo_checkin", "status", before, "belum")
    await db.commit()


async def mark_izin(
    db: AsyncSession, session_id: uuid.UUID, athlete_id: uuid.UUID, user_id: uuid.UUID, reason: str | None,
) -> None:
    session, assigned = await _assigned_guard(db, session_id, user_id)
    await _ensure_opened(db, session, assigned)
    att = await _attendance_row(db, session.id, athlete_id)
    before = att.status
    att.status = "izin"
    att.izin_reason = reason
    att.checked_in_at = _now()
    att.checked_in_by = user_id
    att.izin_by_family = False
    _maybe_record_post_send_event(db, session, user_id, "izin", "status", before, "izin")
    await db.commit()


# ── Scoring (contract decision 8) ────────────────────────────────────────────

async def _scored_material_ids(db: AsyncSession, session: TrainingSession) -> set[uuid.UUID]:
    if session.plan_session_id is None:
        return set()
    rows = (
        await db.execute(select(PlanItem.material_id).where(PlanItem.session_id == session.plan_session_id))
    ).scalars().all()
    return set(rows)


async def upsert_scores(
    db: AsyncSession, session_id: uuid.UUID, athlete_id: uuid.UUID, user_id: uuid.UUID, items: list,
) -> None:
    session, assigned = await _assigned_guard(db, session_id, user_id)
    await _ensure_opened(db, session, assigned)
    att = await _attendance_row(db, session.id, athlete_id)
    if att.status not in PRESENT_STATUSES:
        raise _error("ATHLETE_NOT_CHECKED_IN", "Atlet belum check-in (Hadir/Telat).", 409)
    scored_ids = await _scored_material_ids(db, session)
    for item in items:
        if item.material_id not in scored_ids:
            raise _error("VALIDATION_ERROR", "Materi ini tidak ada di rencana sesi.", 422)
    for item in items:
        existing = (
            await db.execute(
                select(SessionScore).where(
                    SessionScore.session_id == session.id, SessionScore.athlete_id == athlete_id,
                    SessionScore.material_id == item.material_id,
                )
            )
        ).scalar_one_or_none()
        before = existing.score if existing is not None else None
        if existing is not None:
            existing.score = item.score
            existing.by_user_id = user_id
        else:
            row = SessionScore(
                id=uuid.uuid4(), session_id=session.id, athlete_id=athlete_id, material_id=item.material_id,
                score=item.score, by_user_id=user_id,
            )
            try:
                async with db.begin_nested():
                    db.add(row)
                    await db.flush()
            except IntegrityError as exc:
                if not is_unique_violation(exc):
                    raise
                # Two coaches scored the same cell at once: the unique
                # constraint is the real guarantee, not the SELECT above.
                # Last write wins per cell (contract §Concurrency: OK).
                existing = (
                    await db.execute(
                        select(SessionScore).where(
                            SessionScore.session_id == session.id, SessionScore.athlete_id == athlete_id,
                            SessionScore.material_id == item.material_id,
                        )
                    )
                ).scalar_one()
                existing.score = item.score
                existing.by_user_id = user_id
        _maybe_record_post_send_event(db, session, user_id, "score", str(item.material_id), before, item.score)
    await db.commit()


# ── Coach masuk / pulang (contract decision 9) ───────────────────────────────

async def _coach_row(
    db: AsyncSession, session_id: uuid.UUID, coach_profile_id: uuid.UUID,
) -> TrainingSessionCoach:
    row = (
        await db.execute(
            select(TrainingSessionCoach).where(
                TrainingSessionCoach.session_id == session_id,
                TrainingSessionCoach.coach_profile_id == coach_profile_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = TrainingSessionCoach(session_id=session_id, coach_profile_id=coach_profile_id)
        db.add(row)
        await db.flush()
    return row


async def coach_checkin(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID) -> None:
    session, _can_manage, assigned, coach_profile_id, is_assigned = await _get_session_for_actor(
        db, session_id, user_id
    )
    if coach_profile_id is None or not is_assigned:
        raise _error("FORBIDDEN", "Anda tidak bertugas di sesi ini.", 403)
    _check_open_window(session)
    _check_editable(session)
    await _ensure_opened(db, session, assigned)
    row = await _coach_row(db, session.id, coach_profile_id)
    if row.masuk_at is not None:
        raise _error("CONFLICT", "Sudah absen masuk.", 409)
    row.masuk_at = _now()
    _maybe_record_post_send_event(db, session, user_id, "coach_masuk", "masuk_at", None, row.masuk_at)
    await db.commit()


async def coach_checkout(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID) -> None:
    session, _can_manage, assigned, coach_profile_id, is_assigned = await _get_session_for_actor(
        db, session_id, user_id
    )
    if coach_profile_id is None or not is_assigned:
        raise _error("FORBIDDEN", "Anda tidak bertugas di sesi ini.", 403)
    _check_open_window(session)
    _check_editable(session)
    await _ensure_opened(db, session, assigned)
    row = await _coach_row(db, session.id, coach_profile_id)
    if row.masuk_at is None:
        raise _error("COACH_NOT_CHECKED_IN", "Anda belum absen masuk.", 409)
    if row.pulang_at is not None:
        raise _error("CONFLICT", "Sudah absen pulang.", 409)
    row.pulang_at = _now()
    _maybe_record_post_send_event(db, session, user_id, "coach_pulang", "pulang_at", None, row.pulang_at)
    await db.commit()


async def coach_undo(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID) -> None:
    session, _can_manage, _assigned, coach_profile_id, is_assigned = await _get_session_for_actor(
        db, session_id, user_id
    )
    if coach_profile_id is None or not is_assigned:
        raise _error("FORBIDDEN", "Anda tidak bertugas di sesi ini.", 403)
    _check_open_window(session)
    if session.status == "terkirim":
        # contract decision 9: "undo allowed while not sent" — once sent
        # the masuk/pulang record is part of the report (24h edit window
        # covers other fields, not this one).
        raise _error("CONFLICT", "Absen masuk/pulang tidak bisa dibatalkan setelah sesi terkirim.", 409)
    if session.status == "diliburkan":
        raise _error("SESSION_CANCELLED", "Sesi ini diliburkan.", 409)
    row = await _coach_row(db, session.id, coach_profile_id)
    row.masuk_at = None
    row.pulang_at = None
    await db.commit()


# ── Note / incident (contract decision 10) ──────────────────────────────────

async def set_note(
    db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID,
    note: str | None, incident: bool, incident_note: str | None,
) -> None:
    session, assigned = await _assigned_guard(db, session_id, user_id)
    await _ensure_opened(db, session, assigned)
    before_note, before_incident, before_incident_note = session.note, session.incident, session.incident_note
    session.note = note
    session.incident = incident
    session.incident_note = incident_note if incident else None
    if before_note != session.note:
        _maybe_record_post_send_event(db, session, user_id, "note", "note", before_note, session.note)
    if before_incident != session.incident or before_incident_note != session.incident_note:
        _maybe_record_post_send_event(
            db, session, user_id, "incident", "incident", before_incident, session.incident
        )
    if not before_incident and session.incident:
        await _notify_incident(db, session, user_id)
    await db.commit()


# ── Send (contract decisions 7, 9, 10) ───────────────────────────────────────

async def _missing_for_send(db: AsyncSession, session: TrainingSession, coach_profile_id: uuid.UUID | None) -> list[str]:
    missing: list[str] = []
    if coach_profile_id is None:
        return ["Anda belum terdaftar sebagai coach."]
    coach_row = (
        await db.execute(
            select(TrainingSessionCoach).where(
                TrainingSessionCoach.session_id == session.id,
                TrainingSessionCoach.coach_profile_id == coach_profile_id,
            )
        )
    ).scalar_one_or_none()
    if coach_row is None or coach_row.masuk_at is None:
        missing.append("Anda belum absen masuk.")
    scored_ids = await _scored_material_ids(db, session)
    if scored_ids:
        atts = (
            await db.execute(
                select(SessionAttendance).where(
                    SessionAttendance.session_id == session.id, SessionAttendance.status.in_(PRESENT_STATUSES)
                )
            )
        ).scalars().all()
        if atts:
            score_rows = (
                await db.execute(
                    select(SessionScore.athlete_id, SessionScore.material_id).where(
                        SessionScore.session_id == session.id
                    )
                )
            ).all()
            have: dict[uuid.UUID, set[uuid.UUID]] = {}
            for aid, mid in score_rows:
                have.setdefault(aid, set()).add(mid)
            incomplete = [a for a in atts if scored_ids - have.get(a.athlete_id, set())]
            if incomplete:
                names = ", ".join(sorted(a.athlete.name for a in incomplete if a.athlete))
                missing.append(f"Penilaian belum lengkap untuk: {names}.")
    return missing


async def send_readiness(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID) -> list[str]:
    session, _can_manage, _assigned, coach_profile_id, is_assigned = await _get_session_for_actor(
        db, session_id, user_id
    )
    if not is_assigned:
        return ["Anda tidak bertugas di sesi ini."]
    return await _missing_for_send(db, session, coach_profile_id)


async def _notify_families_on_send(db: AsyncSession, session: TrainingSession, atts: list[SessionAttendance]) -> None:
    level_name = session.class_level.name if session.class_level else "Semua level"
    status_label = {"hadir": "Hadir", "telat": "Telat", "izin": "Izin", "alpa": "Alpa"}
    for a in atts:
        athlete = a.athlete
        if athlete is None:
            continue
        text = f"{athlete.name} — {status_label.get(a.status, a.status)} di sesi {level_name} ({session.date:%d-%m-%Y})."
        if session.note:
            text += f" Catatan: {session.note}"
        for uid in await _family_ids_for_athlete(db, athlete):
            db.add(Notification(
                id=uuid.uuid4(), user_id=uid, title="Laporan sesi latihan", message=text[:500], type="info",
                link=f"/anak/{athlete.id}",
            ))


async def send(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID) -> None:
    session = (
        await db.execute(select(TrainingSession).where(TrainingSession.id == session_id).with_for_update())
    ).scalar_one_or_none()
    if session is None:
        raise _error("NOT_FOUND", "Sesi tidak ditemukan", 404)
    assigned = await _assigned_coach_ids(db, session)
    can_manage = await _has_permission(db, user_id, "sessions.manage")
    coach_profile_id = await _actor_coach_profile_id(db, user_id)
    is_assigned = coach_profile_id is not None and coach_profile_id in assigned
    if not can_manage and not is_assigned:
        # Hidden entirely, same as every other row-level check (contract
        # §Permissions): a coach with no view of the session at all.
        raise _error("NOT_FOUND", "Sesi tidak ditemukan", 404)
    if not is_assigned:
        # Visible (sessions.manage) but SEND is still only for coaches on
        # duty — Head Coach/admin do not send someone else's report.
        raise _error("FORBIDDEN", "Anda tidak bertugas di sesi ini.", 403)
    _check_open_window(session)
    if session.status == "diliburkan":
        raise _error("SESSION_CANCELLED", "Sesi ini diliburkan.", 409)
    if session.status == "terkirim":
        raise _error("CONFLICT", "Laporan sudah dikirim.", 409)
    await _ensure_opened(db, session, assigned)
    coach_row = await _coach_row(db, session.id, coach_profile_id)
    if coach_row.masuk_at is None:
        raise _error("COACH_NOT_CHECKED_IN", "Anda belum absen masuk.", 409)
    missing = await _missing_for_send(db, session, coach_profile_id)
    if missing:
        raise _error("SESSION_NOT_READY", "Laporan belum siap dikirim.", 409, details=missing)

    atts = (
        await db.execute(select(SessionAttendance).where(SessionAttendance.session_id == session.id))
    ).scalars().all()
    for a in atts:
        if a.status == "belum":
            a.status = "alpa"
    now = _now()
    session.status = "terkirim"
    session.sent_at = now
    session.sent_by = user_id
    _record_event(db, session.id, user_id, "send", None, None, None)
    await _notify_families_on_send(db, session, atts)
    await db.commit()


# ── Diliburkan (contract decision 5) ─────────────────────────────────────────

async def cancel_session(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID, reason: str) -> None:
    if not await _has_permission(db, user_id, "sessions.manage"):
        raise _error("FORBIDDEN", "Akses ditolak", 403)
    session = (
        await db.execute(select(TrainingSession).where(TrainingSession.id == session_id).with_for_update())
    ).scalar_one_or_none()
    if session is None:
        raise _error("NOT_FOUND", "Sesi tidak ditemukan", 404)
    if session.status == "terkirim":
        raise _error("CONFLICT", "Laporan sudah dikirim, tidak bisa diliburkan.", 409)
    if session.status == "diliburkan":
        raise _error("SESSION_CANCELLED", "Sesi ini sudah diliburkan.", 409)

    assigned = await _assigned_coach_ids(db, session)
    roster = await _roster(db, session)
    session.status = "diliburkan"
    session.cancel_reason = reason
    _record_event(db, session.id, user_id, "diliburkan", "status", session.status, "diliburkan")

    level_name = session.class_level.name if session.class_level else "Semua level"
    base_msg = f"Sesi {level_name} ({session.date:%d-%m-%Y}) diliburkan. Alasan: {reason}"
    for a in roster:
        for uid in await _family_ids_for_athlete(db, a):
            db.add(Notification(
                id=uuid.uuid4(), user_id=uid, title="Sesi latihan diliburkan", message=base_msg[:500],
                type="warning", link=None,
            ))
    if assigned:
        coach_user_ids = (
            await db.execute(select(CoachProfile.user_id).where(CoachProfile.id.in_(assigned)))
        ).scalars().all()
        for uid in coach_user_ids:
            db.add(Notification(
                id=uuid.uuid4(), user_id=uid, title="Sesi latihan diliburkan", message=base_msg[:500],
                type="warning", link=f"/sesi-latihan?sesi={session.id}",
            ))
    await db.commit()


# ── Kirim pengingat (Dashboard coach Tahap 2 §3) ─────────────────────────────

def _needs_reminder(att: SessionAttendance | None) -> bool:
    """Roster athlete with no RSVP, no izin and status belum (contract §3).

    `att is None` happens for a not-yet-opened session with no prior family
    RSVP/izin row either — that counts as \"belum, no RSVP\" too.
    """
    if att is None:
        return True
    return att.status == "belum" and not att.rsvp_confirmed


async def _last_remind_at(db: AsyncSession, session_id: uuid.UUID) -> datetime | None:
    row = (
        await db.execute(
            select(SessionEvent.at).where(SessionEvent.session_id == session_id, SessionEvent.kind == "remind")
            .order_by(SessionEvent.at.desc()).limit(1)
        )
    ).scalar_one_or_none()
    return row


async def remind(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID) -> int:
    """"Kirim pengingat": in-app notification to both parents of every
    roster athlete who still has no RSVP, no izin and status belum
    (contract §3). Assigned coach / can_manage only (same visibility rule
    as every other row-level session action); rate-limited to once per
    session per 30 minutes using the latest `session_events` "remind" row
    — reusing that table instead of a migration (contract: a migration is
    only for the rate limit, and only if nothing existing fits).
    """
    session, can_manage, _assigned, _cpid, is_assigned = await _get_session_for_actor(db, session_id, user_id)
    if not is_assigned and not can_manage:
        raise _error("FORBIDDEN", "Anda tidak bertugas di sesi ini.", 403)
    if session.status == "diliburkan":
        raise _error("SESSION_CANCELLED", "Sesi ini diliburkan.", 409)
    if session.status == "terkirim":
        raise _error("CONFLICT", "Laporan sudah dikirim.", 409)
    now = _now()
    if now >= session_start_utc(session):
        raise _error("SESSION_STARTED", "Sesi sudah dimulai.", 409)

    last_at = await _last_remind_at(db, session.id)
    if last_at is not None and now - last_at < REMIND_COOLDOWN:
        minutes = max(1, int((now - last_at).total_seconds() // 60))
        raise _error("CONFLICT", f"Pengingat sudah dikirim {minutes} menit lalu.", 409)

    # Local import: family/service.py imports this module at module load
    # time (sessions.service), so importing it back at module level here
    # would be a circular import — this function-local import only runs
    # once both modules already exist.
    from app.api.v1.family.service import family_member_ids_map

    roster = await _roster(db, session)
    atts = {
        a.athlete_id: a
        for a in (
            await db.execute(select(SessionAttendance).where(SessionAttendance.session_id == session.id))
        ).scalars()
    }
    eligible = [a for a in roster if _needs_reminder(atts.get(a.id))]
    roots = [a.account_id for a in eligible]
    members_map = await family_member_ids_map(db, roots)
    level_name = session.class_level.name if session.class_level else "Semua level"

    sent = 0
    for a in eligible:
        text = (
            f"Konfirmasi kehadiran {a.name} untuk sesi {level_name} malam ini "
            f"({session.date:%d-%m-%Y}, {session.start_time:%H:%M} WIB) belum ada. "
            "Yuk konfirmasi sebelum sesi dimulai."
        )
        for uid in members_map.get(a.account_id, {a.account_id}):
            db.add(Notification(
                id=uuid.uuid4(), user_id=uid, title="Pengingat konfirmasi hadir", message=text[:500],
                type="info", link=f"/anak/{a.id}",
            ))
            sent += 1
    # The cooldown fires regardless of `sent` (contract: "once per session
    # per 30 minutes", not "once per session with recipients") — an empty
    # roster or an all-confirmed roster still consumes the window.
    _record_event(db, session.id, user_id, "remind", None, None, sent)
    await db.commit()
    return sent


# ── Week list ─────────────────────────────────────────────────────────────────

async def week_list(db: AsyncSession, user_id: uuid.UUID, monday: date, mine: bool) -> list[dict]:
    await ensure_week(db, monday)
    sessions = (
        await db.execute(
            select(TrainingSession)
            .where(TrainingSession.date >= monday, TrainingSession.date <= monday + timedelta(days=6))
            .order_by(TrainingSession.date, TrainingSession.start_time)
        )
    ).scalars().all()
    can_manage = await _has_permission(db, user_id, "sessions.manage")
    coach_profile_id = await _actor_coach_profile_id(db, user_id)
    assigned_map = await _assigned_coach_ids_bulk(db, sessions)
    out = []
    for s in sessions:
        assigned = assigned_map.get(s.id, set())
        is_mine = coach_profile_id is not None and coach_profile_id in assigned
        if not can_manage and not is_mine:
            continue
        if mine and not is_mine:
            continue
        out.append({
            "id": s.id, "date": s.date, "start_time": s.start_time, "end_time": s.end_time, "status": s.status,
            "class_level_name": s.class_level.name if s.class_level else "Semua level",
            "program_name": s.program.name, "venue_name": s.venue.name if s.venue else None,
            "is_mine": is_mine, "has_materials": s.plan_session_id is not None,
            "opens_at": opens_at(s),
        })
    return out


# ── Detail ────────────────────────────────────────────────────────────────────

async def _prev_scores(
    db: AsyncSession, session: TrainingSession, athlete_ids: list[uuid.UUID], material_ids: set[uuid.UUID],
) -> dict[tuple[uuid.UUID, uuid.UUID], int]:
    if not athlete_ids or not material_ids:
        return {}
    rows = (
        await db.execute(
            select(SessionScore.athlete_id, SessionScore.material_id, SessionScore.score, TrainingSession.date)
            .join(TrainingSession, TrainingSession.id == SessionScore.session_id)
            .where(
                SessionScore.athlete_id.in_(athlete_ids), SessionScore.material_id.in_(material_ids),
                TrainingSession.status == "terkirim", TrainingSession.id != session.id,
                TrainingSession.date < session.date,
            )
            .order_by(TrainingSession.date.desc())
        )
    ).all()
    out: dict[tuple[uuid.UUID, uuid.UUID], int] = {}
    for aid, mid, score, _d in rows:
        out.setdefault((aid, mid), score)
    return out


async def get_detail(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID) -> dict:
    session, can_manage, assigned, coach_profile_id, is_assigned = await _get_session_for_actor(
        db, session_id, user_id
    )
    now = _now()
    # Check-in window (design "Check-in dibuka 60 menit sebelum sesi"): a
    # session not yet open is never snapshotted just by being looked at —
    # status stays "terjadwal" and roster_opened_at stays NULL. What is
    # returned instead is a LIVE preview (same row shape, nothing
    # persisted) so the FE can still show who would be on the roster.
    window_open = session.roster_opened_at is not None or now >= opens_at(session)

    if window_open and session.status in OPEN_STATUSES:
        await _ensure_opened(db, session, assigned)
        await db.commit()
        # Expire only this session (not expire_all): a wider expire would
        # also blow away every other already-loaded object sharing this
        # AsyncSession (harmless in production — one request, one session —
        # but it is the test session too, and later synchronous attribute
        # reads on fixture objects would then try to lazy-load outside of
        # an awaited call and crash with MissingGreenlet).
        db.expire(session)
        # Not db.get(): an expired instance refreshed through db.get() does
        # not reliably re-run its selectin eager loads, which then try to
        # lazy-load (e.g. attendance.athlete) outside of an awaited call and
        # crash with MissingGreenlet. A fresh select() does.
        session = (
            await db.execute(select(TrainingSession).where(TrainingSession.id == session_id))
        ).scalar_one()

    materials: list[dict] = []
    if session.plan_session_id is not None:
        items = (
            await db.execute(
                select(PlanItem).where(PlanItem.session_id == session.plan_session_id).order_by(PlanItem.position)
            )
        ).scalars().all()
        material_ids = [i.material_id for i in items]
        names = dict(
            (
                await db.execute(
                    select(CurriculumMaterial.id, CurriculumMaterial.name).where(CurriculumMaterial.id.in_(material_ids))
                )
            ).all()
        ) if material_ids else {}
        materials = [
            {"material_id": i.material_id, "name": names.get(i.material_id, "?"), "minutes": i.minutes, "position": i.position}
            for i in items
        ]
    scored_ids = {m["material_id"] for m in materials}

    if not window_open:
        # Live preview: no roster/coach snapshot has happened yet, BUT a
        # family may already have RSVP'd or sent izin before the check-in
        # window even opened (Jadwal latihan, kontrak jadwal-latihan.md) —
        # those write straight into session_attendance regardless of
        # roster_opened_at, so an existing row per roster athlete is read
        # here too, not assumed empty.
        roster = await _roster(db, session)
        prev_scores = await _prev_scores(db, session, [a.id for a in roster], scored_ids)
        coaches_out = [
            {
                "coach_profile_id": cid, "name": "?", "masuk_at": None, "pulang_at": None,
                "is_me": coach_profile_id is not None and cid == coach_profile_id,
            }
            for cid in assigned
        ]
        if assigned:
            names = dict(
                (
                    await db.execute(
                        select(CoachProfile.id, User.name).join(User, User.id == CoachProfile.user_id)
                        .where(CoachProfile.id.in_(assigned))
                    )
                ).all()
            )
            for c in coaches_out:
                c["name"] = names.get(c["coach_profile_id"], "?")
        my_coach_checked_in = False
        pre_atts = {
            att.athlete_id: att
            for att in (
                await db.execute(select(SessionAttendance).where(SessionAttendance.session_id == session.id))
            ).scalars()
        }
        by_ids = {a.checked_in_by for a in pre_atts.values() if a.checked_in_by}
        by_names = dict((await db.execute(select(User.id, User.name).where(User.id.in_(by_ids)))).all()) if by_ids else {}
        athletes_out = []
        summary = {"belum": 0, "hadir": 0, "telat": 0, "izin": 0, "alpa": 0}
        for a in roster:
            att = pre_atts.get(a.id)
            status = att.status if att is not None else "belum"
            summary[status] = summary.get(status, 0) + 1
            athletes_out.append({
                "athlete_id": a.id, "name": a.name, "status": status,
                "checked_in_at": att.checked_in_at if att is not None else None,
                "checked_in_by_name": by_names.get(att.checked_in_by) if att is not None else None,
                "izin_reason": att.izin_reason if att is not None else None,
                "rsvp": att.rsvp_confirmed if att is not None else False,
                "izin_by_family": att.izin_by_family if att is not None else False,
                "scores": [{"material_id": mid, "score": None, "prev_score": prev_scores.get((a.id, mid))} for mid in scored_ids],
                "scores_complete": not scored_ids,
            })
        local_opens = opens_at(session).replace(tzinfo=UTC).astimezone(CLUB_TZ)
        missing = [f"Check-in dibuka pukul {local_opens:%H:%M} WIB."]
        return {
            "id": session.id, "date": session.date, "start_time": session.start_time, "end_time": session.end_time,
            "status": session.status, "class_level_id": session.class_level_id,
            "class_level_name": session.class_level.name if session.class_level else "Semua level",
            "program_id": session.program_id, "program_name": session.program.name,
            "venue_name": session.venue.name if session.venue else None,
            "opens_at": opens_at(session),
            "has_materials": bool(materials), "materials": materials, "coaches": coaches_out,
            "athletes": athletes_out, "note": session.note, "incident": session.incident,
            "incident_note": session.incident_note, "sent_at": session.sent_at, "sent_by_name": None,
            # Not editable yet (contract: before opens_at every action is
            # refused) — is_locked just means "the FE should not offer
            # edit controls right now", same signal as post-send-24h.
            "editable_until": None, "is_locked": True, "can_send": False, "missing": missing,
            "cancel_reason": session.cancel_reason, "is_assigned": is_assigned, "can_manage": can_manage,
            "my_coach_checked_in": my_coach_checked_in,
            "summary": summary,
        }

    coaches_out = [
        {
            "coach_profile_id": c.coach_profile_id,
            "name": c.coach_profile.user.name if c.coach_profile and c.coach_profile.user else "?",
            "masuk_at": c.masuk_at, "pulang_at": c.pulang_at,
            "is_me": coach_profile_id is not None and c.coach_profile_id == coach_profile_id,
        }
        for c in session.coaches
    ]
    my_coach_checked_in = any(
        c["is_me"] and c["masuk_at"] is not None for c in coaches_out
    )

    attendances = sorted(session.attendances, key=lambda x: x.athlete.name if x.athlete else "")
    prev_scores = await _prev_scores(db, session, [a.athlete_id for a in attendances], scored_ids)
    score_rows = (await db.execute(select(SessionScore).where(SessionScore.session_id == session.id))).scalars().all()
    scores_by_athlete: dict[uuid.UUID, dict[uuid.UUID, int]] = {}
    for sc in score_rows:
        scores_by_athlete.setdefault(sc.athlete_id, {})[sc.material_id] = sc.score

    by_ids = {a.checked_in_by for a in attendances if a.checked_in_by}
    by_names = dict((await db.execute(select(User.id, User.name).where(User.id.in_(by_ids)))).all()) if by_ids else {}

    athletes_out = []
    summary = {"belum": 0, "hadir": 0, "telat": 0, "izin": 0, "alpa": 0}
    for a in attendances:
        summary[a.status] = summary.get(a.status, 0) + 1
        own_scores = scores_by_athlete.get(a.athlete_id, {})
        score_list = [
            {"material_id": mid, "score": own_scores.get(mid), "prev_score": prev_scores.get((a.athlete_id, mid))}
            for mid in scored_ids
        ]
        complete = all(own_scores.get(mid) is not None for mid in scored_ids) if scored_ids else True
        athletes_out.append({
            "athlete_id": a.athlete_id, "name": a.athlete.name if a.athlete else "?", "status": a.status,
            "checked_in_at": a.checked_in_at, "checked_in_by_name": by_names.get(a.checked_in_by),
            "izin_reason": a.izin_reason, "rsvp": a.rsvp_confirmed, "izin_by_family": a.izin_by_family,
            "scores": score_list, "scores_complete": complete,
        })

    until = editable_until(session)
    locked = is_locked(session, now)
    missing: list[str] = []
    can_send_flag = False
    if session.status in OPEN_STATUSES and is_assigned:
        missing = await _missing_for_send(db, session, coach_profile_id)
        can_send_flag = not missing

    sent_by_name = None
    if session.sent_by:
        u = await db.get(User, session.sent_by)
        sent_by_name = u.name if u else None

    return {
        "id": session.id, "date": session.date, "start_time": session.start_time, "end_time": session.end_time,
        "status": session.status, "class_level_id": session.class_level_id,
        "class_level_name": session.class_level.name if session.class_level else "Semua level",
        "program_id": session.program_id, "program_name": session.program.name,
        "venue_name": session.venue.name if session.venue else None,
        "opens_at": opens_at(session),
        "has_materials": bool(materials), "materials": materials, "coaches": coaches_out,
        "athletes": athletes_out, "note": session.note, "incident": session.incident,
        "incident_note": session.incident_note, "sent_at": session.sent_at, "sent_by_name": sent_by_name,
        "editable_until": until, "is_locked": locked, "can_send": can_send_flag, "missing": missing,
        "cancel_reason": session.cancel_reason, "is_assigned": is_assigned, "can_manage": can_manage,
        "my_coach_checked_in": my_coach_checked_in,
        "summary": summary,
    }


# ── Dashboard coach (4.1) ────────────────────────────────────────────────────

async def _attendance_pct(db: AsyncSession, session_ids: list[uuid.UUID]) -> float | None:
    if not session_ids:
        return None
    counts = dict(
        (
            await db.execute(
                select(SessionAttendance.status, func.count())
                .where(SessionAttendance.session_id.in_(session_ids))
                .group_by(SessionAttendance.status)
            )
        ).all()
    )
    counted = sum(counts.get(k, 0) for k in ("hadir", "telat", "izin", "alpa"))
    if not counted:
        return None
    present = counts.get("hadir", 0) + counts.get("telat", 0)
    return round(100 * present / counted, 1)


#: Dashboard coach Tahap 2 §2: Indonesian weekday abbreviations for the
#: "LOKASI LATIHAN" venue note (contract §6 deviation — the sidebar is the
#: global app shell, see the report).
_WEEKDAY_SHORT_ID = ("Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min")


async def _monthly_attendance_pct_map(
    db: AsyncSession, athlete_ids: list[uuid.UUID], today: date,
) -> dict[uuid.UUID, int | None]:
    """Kehadiran bulan ini per athlete (contract §2: "same rule as
    attendance_pct_map, month WIB") -- same counting rule as
    members/service.py::attendance_pct_map (izin excluded entirely, alpa
    counts against, only terkirim sessions count, null with no countable
    session), just windowed to the current calendar month instead of the
    last 3 -- duplicated locally rather than imported, to keep the two
    modules' read models independent (members/service.py is owned
    elsewhere).
    """
    if not athlete_ids:
        return {}
    month_start = today.replace(day=1)
    rows = (
        await db.execute(
            select(SessionAttendance.athlete_id, SessionAttendance.status, func.count())
            .join(TrainingSession, TrainingSession.id == SessionAttendance.session_id)
            .where(
                SessionAttendance.athlete_id.in_(athlete_ids),
                TrainingSession.status == "terkirim",
                TrainingSession.date >= month_start,
                TrainingSession.date <= today,
                SessionAttendance.status.in_(("hadir", "telat", "alpa")),
            )
            .group_by(SessionAttendance.athlete_id, SessionAttendance.status)
        )
    ).all()
    counts: dict[uuid.UUID, dict[str, int]] = {}
    for athlete_id, status, n in rows:
        counts.setdefault(athlete_id, {})[status] = n
    result: dict[uuid.UUID, int | None] = {}
    for athlete_id in athlete_ids:
        c = counts.get(athlete_id)
        if not c:
            result[athlete_id] = None
            continue
        present = c.get("hadir", 0) + c.get("telat", 0)
        total = present + c.get("alpa", 0)
        result[athlete_id] = round(present / total * 100) if total else None
    return result


def _venue_note(weekdays: set[int]) -> str:
    """Note built from which weekdays this week's schedule actually meets
    at the venue (contract §6: "venues from training data", not the
    design's literal sample text -- design v8 is explicitly sample data
    only).
    """
    names = [_WEEKDAY_SHORT_ID[d] for d in sorted(weekdays)]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " & " + names[-1]


def _class_label(session: TrainingSession) -> str:
    """Contract §1: "Semua kelas - Swift, Canopus, Sirius" for an
    all-level session, else the single level's own name.
    """
    if session.class_level_id is not None:
        return session.class_level.name if session.class_level else "Semua level"
    names = [lv.name for lv in session.program.levels] if session.program else []
    return "Semua kelas" + (" · " + ", ".join(names) if names else "")


async def coach_dashboard(db: AsyncSession, user_id: uuid.UUID) -> dict:
    coach_profile_id = await _actor_coach_profile_id(db, user_id)
    if coach_profile_id is None:
        raise _error("NOT_FOUND", "Profil coach tidak ditemukan.", 404)

    level_ids = set(
        (
            await db.execute(
                select(ClassLevelCoach.class_level_id).where(ClassLevelCoach.coach_profile_id == coach_profile_id)
            )
        ).scalars()
    )
    level_ids |= set(
        (
            await db.execute(
                select(CoachAssistedLevel.class_level_id).where(CoachAssistedLevel.coach_id == coach_profile_id)
            )
        ).scalars()
    )

    today = club_today()
    monday = monday_of(today)
    await ensure_week(db, monday)

    active_athletes = 0
    if level_ids:
        active_athletes = (
            await db.execute(
                select(func.count()).where(Athlete.status == "active", Athlete.level_id.in_(level_ids))
            )
        ).scalar_one()

    all_week = (
        await db.execute(
            select(TrainingSession)
            .where(TrainingSession.date >= monday, TrainingSession.date <= monday + timedelta(days=6))
            .order_by(TrainingSession.date, TrainingSession.start_time)
        )
    ).scalars().all()
    my_week = []
    assigned_map = await _assigned_coach_ids_bulk(db, all_week)
    for s in all_week:
        assigned = assigned_map.get(s.id, set())
        if coach_profile_id in assigned:
            my_week.append(s)

    sent_this_week = [s for s in my_week if s.status == "terkirim"]
    attendance_pct_week = await _attendance_pct(db, [s.id for s in sent_this_week])

    classes = []
    if level_ids:
        levels = (
            await db.execute(select(ClassLevel).where(ClassLevel.id.in_(level_ids)))
        ).scalars().all()
        member_counts = dict(
            (
                await db.execute(
                    select(Athlete.level_id, func.count())
                    .where(Athlete.status == "active", Athlete.level_id.in_(level_ids))
                    .group_by(Athlete.level_id)
                )
            ).all()
        )
        for lv in sorted(levels, key=lambda x: x.order_index):
            lv_sent_ids = [s.id for s in sent_this_week if s.class_level_id == lv.id]
            classes.append({
                "class_level_id": lv.id, "name": lv.name, "member_count": member_counts.get(lv.id, 0),
                "attendance_pct_week": await _attendance_pct(db, lv_sent_ids),
            })

    schedule = [
        {
            "session_id": s.id, "date": s.date, "start_time": s.start_time, "end_time": s.end_time,
            "class_level_name": s.class_level.name if s.class_level else "Semua level",
            "program_name": s.program.name, "venue_name": s.venue.name if s.venue else None,
            "status": s.status, "is_today": s.date == today,
        }
        for s in my_week
    ]
    # contract §1: multiple sessions today -> show the next upcoming, or
    # the running one; a session already sent ("terkirim") has nothing
    # left on this card.
    today_candidates = [s for s in my_week if s.date == today and s.status != "diliburkan"]
    today_session = next((s for s in today_candidates if s.status != "terkirim"), None)

    attention: list[dict] = []
    if level_ids:
        cutoff = today - timedelta(days=30)
        alpa_counts = dict(
            (
                await db.execute(
                    select(SessionAttendance.athlete_id, func.count())
                    .join(TrainingSession, TrainingSession.id == SessionAttendance.session_id)
                    .where(
                        SessionAttendance.status == "alpa", TrainingSession.date >= cutoff,
                        TrainingSession.date <= today, TrainingSession.class_level_id.in_(level_ids),
                    )
                    .group_by(SessionAttendance.athlete_id)
                )
            ).all()
        )
        flagged_alpa = {aid for aid, cnt in alpa_counts.items() if cnt >= 3}
        athletes = (
            await db.execute(select(Athlete).where(Athlete.status == "active", Athlete.level_id.in_(level_ids)))
        ).scalars().all()
        # Tahap 2 §5: health_letter (surat sehat) removed -- it no longer
        # exists in design v8. alpa_3x is the only reason left.
        for a in athletes:
            if a.id in flagged_alpa:
                attention.append({
                    "athlete_id": a.id, "name": a.name, "reason": "alpa_3x",
                    "detail": f"{alpa_counts[a.id]}x alpa dalam 30 hari",
                })

    # ── §1/§2: "Sesi hari ini" card + "Absensi malam ini" roster ────────────
    now = _now()
    today_out: dict | None = None
    roster_out: list[dict] = []
    if today_session is not None:
        roster_athletes = await _roster(db, today_session)
        pre_atts = {
            a.athlete_id: a
            for a in (
                await db.execute(
                    select(SessionAttendance).where(SessionAttendance.session_id == today_session.id)
                )
            ).scalars()
        }
        confirmed_count = 0
        izin_count = 0
        remind_eligible_count = 0
        for a in roster_athletes:
            att = pre_atts.get(a.id)
            status = att.status if att is not None else "belum"
            rsvp = att.rsvp_confirmed if att is not None else False
            # contract §1 "define and document": already checked in (Hadir/
            # Telat) counts, PLUS a belum athlete whose family already
            # RSVP'd -- a running "who we can count on" total, not just
            # one or the other.
            if status in PRESENT_STATUSES or (status == "belum" and rsvp):
                confirmed_count += 1
            if status == "izin":
                izin_count += 1
            if _needs_reminder(att):
                remind_eligible_count += 1

        window_open = today_session.roster_opened_at is not None or now >= opens_at(today_session)
        locked = is_locked(today_session, now)
        lock_reason = None
        if not window_open:
            local_opens = opens_at(today_session).replace(tzinfo=UTC).astimezone(CLUB_TZ)
            lock_reason = f"Check-in dibuka pukul {local_opens:%H:%M} WIB."
        elif locked:
            lock_reason = "Sesi sudah dikunci (lebih dari 24 jam setelah laporan dikirim)."

        monthly_pct_map = await _monthly_attendance_pct_map(db, [a.id for a in roster_athletes], today)
        for a in roster_athletes[:8]:
            att = pre_atts.get(a.id)
            roster_out.append({
                "athlete_id": a.id, "name": a.name,
                "class_level_name": a.level.name if a.level else None,
                "monthly_pct": monthly_pct_map.get(a.id),
                "status": att.status if att is not None else "belum",
                "rsvp": att.rsvp_confirmed if att is not None else False,
                "izin_by_family": att.izin_by_family if att is not None else False,
            })

        today_out = {
            "session_id": today_session.id, "status": today_session.status, "date": today_session.date,
            "start_time": today_session.start_time, "end_time": today_session.end_time,
            "day_name": _WEEKDAY_NAMES_ID[today_session.date.weekday()],
            "program_name": today_session.program.name, "class_label": _class_label(today_session),
            "venue_name": today_session.venue.name if today_session.venue else None,
            "roster_count": len(roster_athletes), "confirmed_count": confirmed_count,
            "izin_count": izin_count, "remind_eligible_count": remind_eligible_count,
            "started": now >= session_start_utc(today_session),
            "checkin_open": window_open and not locked,
            "lock_reason": lock_reason,
        }

    # ── §4: KPI deltas vs last week ──────────────────────────────────────────
    active_athletes_delta = 0
    if level_ids:
        cutoff7 = today - timedelta(days=6)
        active_athletes_delta = (
            await db.execute(
                select(func.count()).where(
                    Athlete.status == "active", Athlete.level_id.in_(level_ids),
                    func.coalesce(Athlete.decided_at, Athlete.created_at) >= cutoff7,
                )
            )
        ).scalar_one()

    prev_monday = monday - timedelta(days=7)
    prev_week_end = monday - timedelta(days=1)
    prev_week_sessions = (
        await db.execute(
            select(TrainingSession).where(
                TrainingSession.date >= prev_monday, TrainingSession.date <= prev_week_end,
            )
        )
    ).scalars().all()
    prev_assigned_map = await _assigned_coach_ids_bulk(db, prev_week_sessions)
    prev_sent_ids = [
        s.id for s in prev_week_sessions
        if s.status == "terkirim" and coach_profile_id in prev_assigned_map.get(s.id, set())
    ]
    prev_attendance_pct_week = await _attendance_pct(db, prev_sent_ids)
    attendance_pct_week_delta = None
    if prev_attendance_pct_week is not None and attendance_pct_week is not None:
        attendance_pct_week_delta = round(attendance_pct_week - prev_attendance_pct_week, 1)

    # ── §6 deviation: "LOKASI LATIHAN" card (the sidebar is the global app
    # shell shared by every role -- see the report), venues from this
    # week's own schedule.
    venue_days: dict[str, set[int]] = {}
    for s in my_week:
        if s.venue is None:
            continue
        venue_days.setdefault(s.venue.name, set()).add(s.date.weekday())
    venues = [
        {"name": name, "note": _venue_note(days)}
        for name, days in sorted(venue_days.items())
    ]

    return {
        "kpi": {
            "active_athletes": active_athletes, "attendance_pct_week": attendance_pct_week,
            "sessions_sent": len(sent_this_week), "sessions_total": len(my_week),
            "active_athletes_delta": active_athletes_delta,
            "attendance_pct_week_delta": attendance_pct_week_delta,
        },
        "classes": classes, "schedule": schedule, "attention": attention,
        "today_session_id": today_session.id if today_session else None,
        # Uji level needs a re-assessment the app does not model yet (no
        # retake/asesmen-ulang flow exists in Tahap 1) — always "not
        # available" rather than guessing readiness from attendance alone.
        "uji_level": {"available": False, "message": "Belum tersedia — perlu asesmen ulang."},
        "today": today_out, "roster": roster_out, "venues": venues,
    }
