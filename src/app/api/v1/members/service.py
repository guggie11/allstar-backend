"""Anggota (Kelas + Anggota Tahap 1, kontrak kelas-anggota.md).

Member = athlete whose status is one of MEMBER_STATUSES (active, cuti,
nonaktif) — the set an athlete reaches only via a Tahap B "terima" decision
and never leaves except through the status actions here. Every mutation
locks the athlete row (FOR UPDATE) before changing it, and writes an
athlete_member_events row recording what changed — the member's history.
"""
import calendar
import uuid
from datetime import UTC, date, datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.family import service as family_service
from app.api.v1.finance import service as finance_service
from app.api.v1.registration.service import age_on, club_today
from app.core.exceptions import AppException
from app.models.coach import CoachProfile
from app.models.registration import (
    MEMBER_EVENT_KINDS,
    MEMBER_STATUSES,
    REASON_REQUIRED_STATUSES,
    Athlete,
    AthleteMemberEvent,
    RegistrantProfile,
)
from app.models.session import SessionAttendance, TrainingSession
from app.models.training import ClassLevel, ClassLevelCoach, Program
from app.models.user import User

#: Status machine (contract decision 3): cuti and nonaktif reachable from
#: any other member status and from each other; "active" is "aktifkan lagi".
_TRANSITIONS: dict[str, set[str]] = {
    "active": {"cuti", "nonaktif"},
    "cuti": {"active", "nonaktif"},
    "nonaktif": {"active", "cuti"},
}


def _error(code: str, message: str, status: int) -> AppException:
    return AppException(code=code, message=message, status_code=status)


def _not_found() -> AppException:
    return _error("NOT_FOUND", "Anggota tidak ditemukan", 404)


async def _lock_member(db: AsyncSession, athlete_id: uuid.UUID) -> Athlete:
    """Row lock (FOR UPDATE) held until commit — two moves of the same
    athlete at once must serialize, not interleave (contract §Tests)."""
    athlete = (
        await db.execute(select(Athlete).where(Athlete.id == athlete_id).with_for_update())
    ).scalar_one_or_none()
    if athlete is None or athlete.status not in MEMBER_STATUSES:
        raise _not_found()
    return athlete


async def _level_coach_ids(db: AsyncSession, level_id: uuid.UUID) -> set[uuid.UUID]:
    """Coach profile ids a level has, read straight from the join table —
    never through a cached ORM collection, which a sibling request's direct
    insert into class_level_coaches would not be reflected in."""
    rows = await db.execute(
        select(ClassLevelCoach.coach_profile_id).where(ClassLevelCoach.class_level_id == level_id)
    )
    return set(rows.scalars())


async def _lock_level(db: AsyncSession, level_id: uuid.UUID) -> ClassLevel | None:
    """Row lock (FOR UPDATE) on the TARGET level, held until commit.

    Without this, two different athletes moved into the same level at once
    both read "capacity not reached yet" and both commit — the level ends
    up over capacity even though move() checked LEVEL_FULL on both. Locking
    the level (after the athlete, per the fixed lock order athlete(s)-then-
    level — no other path locks a level before an athlete, so this cannot
    deadlock) makes the second call wait, then recount against the first
    call's already-committed seat.
    """
    return (
        await db.execute(select(ClassLevel).where(ClassLevel.id == level_id).with_for_update())
    ).scalar_one_or_none()


async def _parent_info(db: AsyncSession, athlete: Athlete) -> tuple[str | None, str | None]:
    if athlete.is_self:
        return None, None
    account = await db.get(User, athlete.account_id)
    profile = await db.get(RegistrantProfile, athlete.account_id)
    return (account.name if account else None), (profile.phone if profile else None)


async def _parent_map(
    db: AsyncSession, athletes: list[Athlete],
) -> tuple[dict[uuid.UUID, User], dict[uuid.UUID, RegistrantProfile]]:
    """Batch the parent name/phone lookup for a whole page at once (one
    query each, not one db.get() pair per row — that was 2N queries for an
    N-item page)."""
    account_ids = {a.account_id for a in athletes if not a.is_self}
    if not account_ids:
        return {}, {}
    users = {
        u.id: u for u in (await db.execute(select(User).where(User.id.in_(account_ids)))).scalars()
    }
    profiles = {
        p.user_id: p
        for p in (
            await db.execute(select(RegistrantProfile).where(RegistrantProfile.user_id.in_(account_ids)))
        ).scalars()
    }
    return users, profiles


def _level_ref(level: ClassLevel | None) -> dict | None:
    if level is None:
        return None
    return {"id": level.id, "name": level.name, "alias": level.alias}


def _program_ref(program: Program | None) -> dict | None:
    if program is None:
        return None
    return {"id": program.id, "name": program.name}


def _coach_ref(coach: CoachProfile | None) -> dict | None:
    if coach is None:
        return None
    return {"id": coach.id, "name": coach.user.name}


def _list_item(
    a: Athlete, today, users_by_id: dict[uuid.UUID, User], profiles_by_id: dict[uuid.UUID, RegistrantProfile],
    pct_by_id: dict[uuid.UUID, int | None], invoice_status_by_id: dict[uuid.UUID, str],
) -> dict:
    parent_name = None if a.is_self else (users_by_id.get(a.account_id).name if users_by_id.get(a.account_id) else None)
    phone = None if a.is_self else (profiles_by_id.get(a.account_id).phone if profiles_by_id.get(a.account_id) else None)
    return {
        "id": a.id, "reg_no": a.reg_no, "name": a.name, "age": age_on(a.birth_date, today), "sex": a.sex,
        "is_self": a.is_self, "parent_name": parent_name, "phone": phone,
        "level": _level_ref(a.level), "program": _program_ref(a.program), "coach": _coach_ref(a.coach_profile),
        "status": a.status, "since": a.decided_at or a.created_at,
        "attendance_pct": pct_by_id.get(a.id),
        "invoice_status": invoice_status_by_id.get(a.id, "none"),
    }


async def invoice_status_map(db: AsyncSession, athletes: list[Athlete], today: date | None = None) -> dict:
    """Current-month `invoice_status` chip per athlete (kontrak
    kelola-iuran.md §API): cuti/nonaktif is always "dibekukan" (design:
    frozen regardless of any invoice that may exist), active members fall
    back to "none" when no invoice exists yet for the month (e.g. before
    February 2027 or a program not billed monthly) — one batched query for
    the whole page, same pattern as attendance_pct_map.
    """
    today = today or club_today()
    active_ids = [a.id for a in athletes if a.status == "active"]
    by_active = await finance_service.invoice_status_map(db, active_ids, today)
    out: dict[uuid.UUID, str] = {}
    for a in athletes:
        out[a.id] = "dibekukan" if a.status != "active" else by_active.get(a.id, "none")
    return out


def _months_ago(d: date, months: int) -> date:
    """`d` minus `months` calendar months, clamping the day to the target
    month's length (e.g. 31 Jan - 1 month -> 28/29 Feb... here -> 30 Dec)."""
    month = d.month - months
    year = d.year
    while month <= 0:
        month += 12
        year -= 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


async def attendance_pct_map(
    db: AsyncSession, athlete_ids: list[uuid.UUID], today: date | None = None,
) -> dict[uuid.UUID, int | None]:
    """Hadir% per athlete, last 3 months up to today (contract kontrak
    anggota-hadir.md) — the ONE place this rule lives, called for both the
    members list (one batched query for the whole page, never per-row) and
    the member detail.

    Window: sessions dated in [today - 3 months, today] (club_today(), WIB).
    Only sessions whose report was sent/locked count — TrainingSession.status
    == "terkirim" (a session is never both "terkirim" and "diliburkan", so
    filtering on "terkirim" drops diliburkan/cancelled sessions for free,
    along with still-open "terjadwal"/"berlangsung" ones). izin is excluded
    entirely (excused absence, counts in neither side of the ratio); alpa
    counts against the member. Percentage = (hadir + telat) /
    (hadir + telat + alpa) * 100, rounded to the nearest integer. A member
    with no countable session in the window gets null, not 0 — this
    includes nonaktif members, who are computed the same as anyone else
    here; it is the frontend's job to show "—" for them instead.
    """
    if not athlete_ids:
        return {}
    today = today or club_today()
    window_start = _months_ago(today, 3)
    rows = (
        await db.execute(
            select(SessionAttendance.athlete_id, SessionAttendance.status, func.count())
            .join(TrainingSession, TrainingSession.id == SessionAttendance.session_id)
            .where(
                SessionAttendance.athlete_id.in_(athlete_ids),
                TrainingSession.status == "terkirim",
                TrainingSession.date >= window_start,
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


#: contract §Anggota "Perlu tindakan": which MEMBER status an issue tab
#: implicitly filters to (same keys as summary()'s issues[].kind).
#: "any" is the combined tab (union of all four) and has no single status.
_ISSUE_STATUS = {"no_level": "active", "no_program": "active", "over_capacity": "active", "cuti": "cuti"}
_ISSUE_KINDS = (*_ISSUE_STATUS, "any")


def _over_capacity_level_ids_subquery():
    """Active-member count per level, correlated against class_levels.capacity.

    Strictly over (>), not at (>=): a level exactly at capacity is full,
    not "melebihi kapasitas" — it does not belong on Perlu tindakan.
    """
    member_count_subq = (
        select(func.count())
        .select_from(Athlete)
        .where(Athlete.status == "active", Athlete.level_id == ClassLevel.id)
        .correlate(ClassLevel)
        .scalar_subquery()
    )
    return select(ClassLevel.id).where(ClassLevel.capacity.is_not(None), member_count_subq > ClassLevel.capacity)


def _issue_predicate(issue: str):
    if issue == "no_level":
        return and_(Athlete.status == "active", Athlete.level_id.is_(None))
    if issue == "no_program":
        # athletes.program_id is NOT NULL, so this can never actually match
        # today — kept for the contract's "member without program" item and
        # in case that column is ever made nullable (e.g. a program removed
        # out from under an existing member).
        return and_(Athlete.status == "active", Athlete.program_id.is_(None))
    if issue == "over_capacity":
        return and_(Athlete.status == "active", Athlete.level_id.in_(_over_capacity_level_ids_subquery()))
    return Athlete.status == "cuti"  # issue == "cuti"


def _any_issue_predicate():
    """The union all four "Perlu tindakan" kinds share (issue=any)."""
    return or_(*(_issue_predicate(k) for k in _ISSUE_STATUS))


async def _needs_action_members_count(db: AsyncSession) -> int:
    """Distinct MEMBERS matched by issue=any — the KPI number (contract
    fix C): summing summary()'s per-issue counts double-counts (a member
    without a level AND in an over-capacity level would count twice) and
    the over_capacity row itself counts LEVELS, not members, so it cannot
    be summed with the others at all. This is the same predicate as
    issue=any, just select(count()) instead of select(Athlete)."""
    return (
        await db.execute(
            select(func.count()).select_from(Athlete).where(
                Athlete.status.in_(MEMBER_STATUSES), _any_issue_predicate()
            )
        )
    ).scalar_one()


async def list_members(
    db: AsyncSession,
    *,
    status: str | None,
    level_id: uuid.UUID | None,
    program_id: uuid.UUID | None,
    coach_id: uuid.UUID | None,
    search: str | None,
    issue: str | None,
    sort: str,
    page: int,
    page_size: int,
) -> dict:
    stmt = select(Athlete).where(Athlete.status.in_(MEMBER_STATUSES))
    if issue is not None:
        if issue not in _ISSUE_KINDS:
            raise _error("VALIDATION_ERROR", "Perlu tindakan tidak dikenal", 422)
        # issue overrides any status= the caller also sent — each kind (and
        # "any", their union) picks its own status(es), not a filter on top
        # of one (contract §Anggota "Perlu tindakan").
        if issue == "any":
            stmt = stmt.where(_any_issue_predicate())
        else:
            stmt = stmt.where(_issue_predicate(issue))
    elif status is not None:
        if status not in MEMBER_STATUSES:
            raise _error("VALIDATION_ERROR", "Status tidak dikenal", 422)
        stmt = stmt.where(Athlete.status == status)
    if level_id is not None:
        stmt = stmt.where(Athlete.level_id == level_id)
    if program_id is not None:
        stmt = stmt.where(Athlete.program_id == program_id)
    if coach_id is not None:
        stmt = stmt.where(Athlete.coach_profile_id == coach_id)
    if search:
        like = f"%{search.strip().lower()}%"
        stmt = stmt.where(
            or_(func.lower(Athlete.name).like(like), func.lower(Athlete.reg_no).like(like))
        )

    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()

    order = {
        "name": Athlete.name.asc(), "-name": Athlete.name.desc(),
        "since": Athlete.created_at.asc(), "-since": Athlete.created_at.desc(),
    }.get(sort)
    if order is None:
        raise _error("VALIDATION_ERROR", "Urutan tidak dikenal", 422)
    stmt = stmt.order_by(order).offset((page - 1) * page_size).limit(page_size)

    rows = (await db.execute(stmt)).scalars().all()
    today = club_today()
    users_by_id, profiles_by_id = await _parent_map(db, rows)
    pct_by_id = await attendance_pct_map(db, [a.id for a in rows], today)
    invoice_status_by_id = await invoice_status_map(db, rows, today)
    items = [_list_item(a, today, users_by_id, profiles_by_id, pct_by_id, invoice_status_by_id) for a in rows]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


async def summary(db: AsyncSession) -> dict:
    counts = dict(
        (
            await db.execute(
                select(Athlete.status, func.count())
                .where(Athlete.status.in_(MEMBER_STATUSES))
                .group_by(Athlete.status)
            )
        ).all()
    )
    active, cuti, nonaktif = counts.get("active", 0), counts.get("cuti", 0), counts.get("nonaktif", 0)
    total = active + cuti + nonaktif

    today = club_today()
    month_start = today.replace(day=1)
    new_this_month = (
        await db.execute(
            select(func.count()).where(
                Athlete.status.in_(MEMBER_STATUSES),
                Athlete.decided_at.is_not(None),
                Athlete.decided_at >= datetime(month_start.year, month_start.month, 1),
            )
        )
    ).scalar_one()

    levels = (await db.execute(select(ClassLevel).where(ClassLevel.is_active.is_(True)))).scalars().all()
    level_member_counts = dict(
        (
            await db.execute(
                select(Athlete.level_id, func.count())
                .where(Athlete.status == "active", Athlete.level_id.is_not(None))
                .group_by(Athlete.level_id)
            )
        ).all()
    )
    per_level = [
        {
            "id": lv.id, "name": lv.name, "alias": lv.alias, "capacity": lv.capacity,
            "member_count": level_member_counts.get(lv.id, 0),
        }
        for lv in sorted(levels, key=lambda lv: lv.order_index)
    ]

    programs = (await db.execute(select(Program).where(Program.is_active.is_(True)))).scalars().all()
    program_member_counts = dict(
        (
            await db.execute(
                select(Athlete.program_id, func.count())
                .where(Athlete.status == "active")
                .group_by(Athlete.program_id)
            )
        ).all()
    )
    per_program = [
        {"id": p.id, "name": p.name, "member_count": program_member_counts.get(p.id, 0)}
        for p in sorted(programs, key=lambda p: p.order_index)
    ]

    no_level = (
        await db.execute(
            select(func.count()).where(Athlete.status == "active", Athlete.level_id.is_(None))
        )
    ).scalar_one()
    no_program = (
        await db.execute(
            select(func.count()).where(Athlete.status == "active", Athlete.program_id.is_(None))
        )
    ).scalar_one()
    over_capacity = sum(
        1 for lv in per_level if lv["capacity"] is not None and lv["member_count"] > lv["capacity"]
    )
    issues = [
        {"kind": "no_level", "label": "Anggota tanpa level", "count": no_level},
        {"kind": "no_program", "label": "Anggota tanpa program", "count": no_program},
        # This counts LEVELS, not members — GET /members?issue=over_capacity
        # lists every member of those levels, which is usually a bigger
        # number (see MemberIssue's docstring).
        {"kind": "over_capacity", "label": f"{over_capacity} level melebihi kapasitas", "count": over_capacity},
        {"kind": "cuti", "label": "Sedang cuti", "count": cuti},
    ]

    return {
        "active": active, "cuti": cuti, "nonaktif": nonaktif, "total": total,
        "new_this_month": new_this_month, "per_level": per_level, "per_program": per_program,
        "issues": issues,
        # The KPI number for "Perlu tindakan" — distinct members matched by
        # issue=any, NOT a sum of the per-issue counts above (contract fix
        # C): those can double-count a member and over_capacity counts
        # levels, not members, so summing them gives the wrong total.
        "needs_action_members": await _needs_action_members_count(db),
    }


#: Status values shown in the history list in Indonesian (contract fix A).
_STATUS_LABELS = {"active": "Aktif", "cuti": "Cuti", "nonaktif": "Nonaktif"}


def _as_uuid(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


async def _events_out(db: AsyncSession, athlete_id: uuid.UUID) -> list[dict]:
    rows = (
        await db.execute(
            select(AthleteMemberEvent)
            .where(AthleteMemberEvent.athlete_id == athlete_id)
            .options(selectinload(AthleteMemberEvent.by_user))
            .order_by(AthleteMemberEvent.at.desc())
        )
    ).scalars().all()

    # Batched label lookups (contract fix A): one query per referenced kind
    # for the whole history, never one per event.
    level_ids, program_ids, coach_ids = set(), set(), set()
    for e in rows:
        target = {"level": level_ids, "program": program_ids, "coach": coach_ids}.get(e.kind)
        if target is None:
            continue
        for raw in (e.from_value, e.to_value):
            uid = _as_uuid(raw)
            if uid is not None:
                target.add(uid)

    level_names: dict[uuid.UUID, str] = {}
    if level_ids:
        level_names = dict(
            (await db.execute(select(ClassLevel.id, ClassLevel.name).where(ClassLevel.id.in_(level_ids)))).all()
        )
    program_names: dict[uuid.UUID, str] = {}
    if program_ids:
        program_names = dict(
            (await db.execute(select(Program.id, Program.name).where(Program.id.in_(program_ids)))).all()
        )
    coach_names: dict[uuid.UUID, str] = {}
    if coach_ids:
        coach_profiles = (
            await db.execute(select(CoachProfile).where(CoachProfile.id.in_(coach_ids)))
        ).scalars().all()
        coach_names = {c.id: c.user.name for c in coach_profiles}

    def _label(kind: str, raw: str | None) -> str | None:
        if raw is None:
            return None
        if kind == "status":
            return _STATUS_LABELS.get(raw, raw)
        uid = _as_uuid(raw)
        if uid is None:
            return raw
        names = {"level": level_names, "program": program_names, "coach": coach_names}.get(kind, {})
        return names.get(uid, raw)

    return [
        {
            "id": e.id, "kind": e.kind, "from_value": e.from_value, "to_value": e.to_value,
            "from_label": _label(e.kind, e.from_value), "to_label": _label(e.kind, e.to_value),
            "reason": e.reason, "by_user_name": e.by_user.name if e.by_user else None, "at": e.at,
        }
        for e in rows
    ]


async def get_detail(db: AsyncSession, athlete_id: uuid.UUID) -> dict:
    a = (await db.execute(select(Athlete).where(Athlete.id == athlete_id))).scalar_one_or_none()
    if a is None or a.status not in MEMBER_STATUSES:
        raise _not_found()
    parent_name, phone = await _parent_info(db, a)
    account = await db.get(User, a.account_id)
    family = await family_service.get_members(db, account) if account else None
    family_accounts = (
        [
            {"user_id": m.user_id, "name": m.name, "relation": m.relation, "phone": m.phone,
             "is_owner": m.is_owner}
            for m in family.members
        ]
        if family is not None
        else []
    )
    coach_options = []
    if a.level is not None:
        ids = await _level_coach_ids(db, a.level.id)
        if ids:
            profiles = (
                await db.execute(select(CoachProfile).where(CoachProfile.id.in_(ids)))
            ).scalars().all()
            coach_options = [_coach_ref(c) for c in profiles]
    history = await _events_out(db, athlete_id)
    pct_by_id = await attendance_pct_map(db, [a.id])
    invoice_status_by_id = await invoice_status_map(db, [a])
    return {
        "id": a.id, "reg_no": a.reg_no, "name": a.name, "birth_date": a.birth_date,
        "age": age_on(a.birth_date, club_today()), "sex": a.sex, "is_self": a.is_self, "status": a.status,
        "level": _level_ref(a.level), "program": _program_ref(a.program), "coach": _coach_ref(a.coach_profile),
        "coach_options": coach_options, "parent_name": parent_name, "phone": phone,
        "family_accounts": family_accounts, "since": a.decided_at or a.created_at,
        "cuti_note": a.decision_note if a.status == "cuti" else None,
        "nonaktif_reason": a.decision_reason if a.status == "nonaktif" else None,
        "history": history,
        "attendance_pct": pct_by_id.get(a.id),
        "invoice_status": invoice_status_by_id.get(a.id, "none"),
    }


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _record_event(
    db: AsyncSession, athlete_id: uuid.UUID, kind: str, from_value, to_value, reason: str | None,
    by_user_id: uuid.UUID | None,
) -> None:
    assert kind in MEMBER_EVENT_KINDS
    db.add(AthleteMemberEvent(
        id=uuid.uuid4(), athlete_id=athlete_id, kind=kind,
        from_value=str(from_value) if from_value is not None else None,
        to_value=str(to_value) if to_value is not None else None,
        reason=reason, by_user_id=by_user_id, at=_now(),
    ))


async def _member_count(db: AsyncSession, level_id: uuid.UUID, exclude_athlete_id: uuid.UUID) -> int:
    return (
        await db.execute(
            select(func.count()).where(
                Athlete.status == "active", Athlete.level_id == level_id, Athlete.id != exclude_athlete_id,
            )
        )
    ).scalar_one()


async def move(
    db: AsyncSession, athlete_id: uuid.UUID, payload, actor_id: uuid.UUID | None,
) -> dict:
    """PATCH move: level/program/coach, one or more at once (contract §Detail panel)."""
    athlete = await _lock_member(db, athlete_id)
    fields = payload.model_fields_set

    level_changed = "level_id" in fields and payload.level_id != athlete.level_id
    final_level_id = payload.level_id if "level_id" in fields else athlete.level_id

    new_level: ClassLevel | None = None
    if level_changed:
        if not (payload.reason and payload.reason.strip()):
            raise _error("VALIDATION_ERROR", "Alasan ubah level wajib diisi.", 422)
        if payload.level_id is not None:
            new_level = await _lock_level(db, payload.level_id)
            if new_level is None or not new_level.is_active:
                raise _error("VALIDATION_ERROR", "Level tidak ditemukan atau tidak aktif.", 422)
            if new_level.capacity is not None:
                occupied = await _member_count(db, new_level.id, athlete.id)
                if occupied >= new_level.capacity:
                    raise _error("LEVEL_FULL", f"Level {new_level.name} sudah penuh.", 409)

    if "program_id" in fields and payload.program_id != athlete.program_id and payload.program_id is not None:
        program = await db.get(Program, payload.program_id)
        if program is None or not program.is_active:
            raise _error("VALIDATION_ERROR", "Program tidak ditemukan atau tidak aktif.", 422)

    # The coach must belong to the level the athlete will end up in; a level
    # change with no explicit coach clears whatever coach was chosen before
    # (contract §Detail panel: "dibersihkan saat level berubah").
    coach_id_set = "coach_profile_id" in fields
    final_coach_id = payload.coach_profile_id if coach_id_set else athlete.coach_profile_id
    if level_changed and not coach_id_set:
        final_coach_id = None
    if final_coach_id is not None:
        check_level_id = final_level_id if level_changed else (athlete.level_id)
        allowed = await _level_coach_ids(db, check_level_id) if check_level_id else set()
        if final_coach_id not in allowed:
            raise _error("COACH_NOT_IN_LEVEL", "Coach harus salah satu coach level ini.", 409)
    if final_level_id is None:
        final_coach_id = None

    before = {"level_id": athlete.level_id, "program_id": athlete.program_id, "coach_profile_id": athlete.coach_profile_id}

    if level_changed:
        _record_event(db, athlete.id, "level", before["level_id"], final_level_id, payload.reason, actor_id)
        athlete.level_id = final_level_id
    if "program_id" in fields and payload.program_id != before["program_id"]:
        _record_event(db, athlete.id, "program", before["program_id"], payload.program_id, payload.reason, actor_id)
        athlete.program_id = payload.program_id
    if final_coach_id != before["coach_profile_id"]:
        _record_event(db, athlete.id, "coach", before["coach_profile_id"], final_coach_id, payload.reason, actor_id)
        athlete.coach_profile_id = final_coach_id
    await db.commit()
    # Scalar FK columns changed above; the relationships built from them
    # (lazy="selectin") were already loaded on this same object earlier in
    # the request and are not auto-refreshed by committing a column change.
    db.expire(athlete, ["level", "program", "coach_profile"])
    return before


async def change_status(
    db: AsyncSession, athlete_id: uuid.UUID, payload, actor_id: uuid.UUID | None,
) -> str:
    athlete = await _lock_member(db, athlete_id)
    if payload.status == athlete.status or payload.status not in _TRANSITIONS.get(athlete.status, set()):
        raise _error(
            "INVALID_TRANSITION", f"Tidak bisa pindah dari {athlete.status} ke {payload.status}.", 409
        )
    if payload.status in REASON_REQUIRED_STATUSES and not (payload.reason and payload.reason.strip()):
        raise _error("VALIDATION_ERROR", "Alasan wajib diisi untuk cuti atau nonaktif.", 422)

    if payload.status == "active" and athlete.level_id is not None:
        # Owner decision: cuti/nonaktif frees the seat (member_count already
        # excludes them); reactivating puts them back in it, so it needs
        # the same capacity check and lock as move() (athlete already
        # locked above, level locked next — same order everywhere).
        level = await _lock_level(db, athlete.level_id)
        if level is not None and level.capacity is not None:
            occupied = await _member_count(db, level.id, athlete.id)
            if occupied >= level.capacity:
                raise _error(
                    "LEVEL_FULL",
                    f"Level {level.name} sudah penuh. Pindahkan ke level lain dulu.",
                    409,
                )

    before = athlete.status
    _record_event(db, athlete.id, "status", before, payload.status, payload.reason, actor_id)
    athlete.status = payload.status
    if payload.status == "cuti":
        athlete.decision_note = payload.reason
        athlete.decision_reason = None
    elif payload.status == "nonaktif":
        athlete.decision_reason = payload.reason
        athlete.decision_note = None
    else:  # back to active
        athlete.decision_note = None
        athlete.decision_reason = None
    await db.commit()
    return before


async def bulk_move(db: AsyncSession, payload, actor_id: uuid.UUID | None) -> dict:
    program = await db.get(Program, payload.program_id)
    if program is None or not program.is_active:
        raise _error("VALIDATION_ERROR", "Program tidak ditemukan atau tidak aktif.", 422)

    moved = 0
    skipped: list[dict] = []
    # Sorted so two concurrent bulk-moves that share some athletes lock them
    # in the same order and wait instead of deadlocking.
    for athlete_id in sorted(dict.fromkeys(payload.athlete_ids)):
        athlete = (
            await db.execute(select(Athlete).where(Athlete.id == athlete_id).with_for_update())
        ).scalar_one_or_none()
        if athlete is None or athlete.status not in MEMBER_STATUSES:
            skipped.append({"athlete_id": athlete_id, "code": "NOT_FOUND", "message": "Anggota tidak ditemukan"})
            continue
        if athlete.program_id != program.id:
            _record_event(db, athlete.id, "program", athlete.program_id, program.id, None, actor_id)
            athlete.program_id = program.id
        moved += 1
    await db.commit()
    return {"moved": moved, "skipped": skipped}
