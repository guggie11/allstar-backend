"""Beranda atlet/orang tua, Tahap A (kontrak beranda-atlet.md) — service.

New module, not family/service.py: the contract asks for this split
explicitly so the parallel Jadwal latihan branch's edits to
family/service.py, family/router.py and sessions/* stay conflict-free with
this one. One aggregate endpoint, `get_athlete_home`, assembled entirely
from rules/helpers that already exist elsewhere (ownership via
`family_service._own_athlete`, Kehadiran via `members_service.
attendance_pct_map`, Komposisi tubuh via `family_service.get_measurements`)
— nothing here reimplements a rule that already has one home.

Sections NOT built here (contract §Owner decision 30 Des 2026 — the data
does not exist yet): Latihan hari ini / check-in, Jadwal minggu depan,
Kurikulum dicapai / Menuju level, Tugas latihan, POIN, training-mix,
Trik sesi lalu. They are simply absent from AthleteHomeOut, not
present-but-empty.
"""
import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.family import service as family_service
from app.api.v1.members.service import attendance_pct_map
from app.api.v1.registration.service import DAYS, club_today
from app.api.v1.sessions import service as sessions_service
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumMaterial
from app.models.family import AthleteRace
from app.models.finance import (
    FinanceInvoice,
    FinancePaymentSubmission,
    FinancePaymentSubmissionInvoice,
)
from app.models.registration import Athlete
from app.models.session import SessionAttendance, SessionScore, TrainingSession
from app.models.training import Program, ProgramSlot
from app.models.user import User
from app.schemas.family import ProgramRef
from app.schemas.family_home import (
    AthleteHomeHeaderOut,
    AthleteHomeOut,
    CoachRef,
    HomeHealthOut,
    HomeHourBarOut,
    HomeHoursWeekOut,
    HomeKpisOut,
    HomeMeasurementOut,
    HomeMeasurementTrendPointOut,
    HomePaymentOut,
    LevelRef,
    NextWeekOut,
    NextWeekSessionOut,
    ReportSessionItemOut,
    ReportSessionOut,
)

#: Mon..Sun short Indonesian weekday names, same order as date.weekday()
#: (the full names already live in registration.service.DAYS — this is just
#: the 3-letter abbreviation the header subtitle and the design use).
_DAY_ABBR = tuple(d[:3] for d in DAYS)
_KIND_LABELS = {"regular": "Reguler", "bersama": "Bersama", "libur": "Libur"}

#: contract point 6: an athlete not yet accepted onto a class has no level,
#: no sessions, no invoices worth showing — the Beranda training KPIs (and
#: the jam-latihan bar, which needs the same sessions) are null, not zero.
_GATED_STATUSES = ("pending", "trial")


def _level_ref(athlete: Athlete) -> LevelRef | None:
    if athlete.level is None:
        return None
    return LevelRef(id=athlete.level.id, name=athlete.level.name, alias=athlete.level.alias)


def _program_ref(athlete: Athlete) -> ProgramRef | None:
    if athlete.program is None:
        return None
    return ProgramRef(id=athlete.program.id, name=athlete.program.name)


def _coach_ref(athlete: Athlete) -> CoachRef | None:
    if athlete.coach_profile is None:
        return None
    return CoachRef(id=athlete.coach_profile.id, name=athlete.coach_profile.user.name)


async def _header(db: AsyncSession, athlete: Athlete) -> AthleteHomeHeaderOut:
    covers = await family_service._cover_ids(db, [athlete.id])
    return AthleteHomeHeaderOut(
        id=athlete.id, name=athlete.name, first_name=family_service.first_name(athlete.name),
        initials=family_service.initials(athlete.name), status=athlete.status,
        level=_level_ref(athlete), program=_program_ref(athlete), coach=_coach_ref(athlete),
        member_since=athlete.decided_at or athlete.created_at, cover_photo_id=covers.get(athlete.id),
    )


def _month_bounds(today: date) -> tuple[date, date]:
    """[this WIB month's 1st, next month's 1st) — a half-open range so the
    query never needs calendar.monthrange."""
    start = today.replace(day=1)
    end = date(start.year + 1, 1, 1) if start.month == 12 else date(start.year, start.month + 1, 1)
    return start, end


async def _sessions_month_kpi(db: AsyncSession, athlete_id: uuid.UUID, today: date) -> tuple[int, int]:
    """(attended, total) for "Sesi bulan ini" (contract point 2): same rule
    as members_service.attendance_pct_map — only a session whose report has
    been sent/locked (TrainingSession.status == "terkirim") is countable at
    all. A session is never both "terkirim" and "diliburkan", so filtering
    on "terkirim" drops diliburkan sessions for free, along with still-open
    "terjadwal"/"berlangsung" ones: an attendance row recorded ahead of the
    coach actually sending the report must NOT move this KPI yet. total is
    every non-izin attendance row on a terkirim session this WIB month;
    attended is the hadir+telat subset of that same set.

    (This is deliberately a different source set from `_hours_week`, which
    keeps counting hadir/telat check-ins regardless of terkirim — the jam
    latihan bar reflects check-ins already recorded today, not yet-sent
    reports, so it is not run through this same filter.)
    """
    start, end = _month_bounds(today)
    rows = (
        await db.execute(
            select(SessionAttendance.status, func.count())
            .join(TrainingSession, TrainingSession.id == SessionAttendance.session_id)
            .where(
                SessionAttendance.athlete_id == athlete_id,
                SessionAttendance.status != "izin",
                TrainingSession.status == "terkirim",
                TrainingSession.date >= start, TrainingSession.date < end,
            )
            .group_by(SessionAttendance.status)
        )
    ).all()
    total = sum(n for _status, n in rows)
    attended = sum(n for status, n in rows if status in ("hadir", "telat"))
    return attended, total


async def _races_this_year(db: AsyncSession, athlete_id: uuid.UUID, today: date) -> int:
    start, end = date(today.year, 1, 1), date(today.year + 1, 1, 1)
    return (
        await db.execute(
            select(func.count()).select_from(AthleteRace)
            .where(AthleteRace.athlete_id == athlete_id, AthleteRace.race_date >= start, AthleteRace.race_date < end)
        )
    ).scalar_one()


async def _kpis(db: AsyncSession, athlete_id: uuid.UUID, today: date) -> HomeKpisOut:
    attended, total = await _sessions_month_kpi(db, athlete_id, today)
    races = await _races_this_year(db, athlete_id, today)
    pct_map = await attendance_pct_map(db, [athlete_id], today)
    return HomeKpisOut(
        sessions_month_attended=attended, sessions_month_total=total,
        races_this_year=races, attendance_3mo_pct=pct_map.get(athlete_id),
    )


async def _hours_week(db: AsyncSession, athlete_id: uuid.UUID, today: date) -> HomeHoursWeekOut:
    """contract point 3: Mon-Sun WIB, hours = duration of sessions attended
    hadir/telat (izin/alpa/belum contribute nothing)."""
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)
    rows = (
        await db.execute(
            select(TrainingSession.date, TrainingSession.start_time, TrainingSession.end_time)
            .join(SessionAttendance, SessionAttendance.session_id == TrainingSession.id)
            .where(
                SessionAttendance.athlete_id == athlete_id,
                SessionAttendance.status.in_(("hadir", "telat")),
                TrainingSession.date >= week_start, TrainingSession.date <= week_end,
            )
        )
    ).all()
    hours_by_day: dict[date, float] = {week_start + timedelta(days=i): 0.0 for i in range(7)}
    for day, start_time, end_time in rows:
        duration_h = (datetime.combine(day, end_time) - datetime.combine(day, start_time)).total_seconds() / 3600
        hours_by_day[day] += duration_h
    bars = [
        HomeHourBarOut(weekday=i, date=week_start + timedelta(days=i), hours=round(hours_by_day[week_start + timedelta(days=i)], 2))
        for i in range(7)
    ]
    return HomeHoursWeekOut(
        bars=bars, total_hours=round(sum(b.hours for b in bars), 2), week_start=week_start, week_end=week_end,
    )


async def _measurement(db: AsyncSession, athlete_id: uuid.UUID) -> HomeMeasurementOut:
    """contract point 4: reuses family_service._measurements_page — the
    measurement-building half of get_measurements, minus the ownership
    re-check (the Athlete is already loaded + checked once, by
    get_athlete_home's own _own_athlete call) — for the card, and derives
    the 6-month trend from the same `series` it already returns — the
    latest point per calendar month, last 6 such months.
    """
    page = await family_service._measurements_page(db, athlete_id)
    by_month: dict[tuple[int, int], HomeMeasurementTrendPointOut] = {}
    for point in page.series:
        by_month[(point.date.year, point.date.month)] = HomeMeasurementTrendPointOut(
            date=point.date, weight_kg=point.weight_kg,
        )
    last_keys = sorted(by_month)[-6:]
    return HomeMeasurementOut(has_data=page.latest is not None, latest=page.latest, trend=[by_month[k] for k in last_keys])


def _invoice_status(invoice: FinanceInvoice | None, today: date) -> str:
    """Same display vocabulary as PaymentKidOut / payments_service._display_status."""
    if invoice is None:
        return "none"
    if invoice.pending_submission_id is not None:
        return "menunggu"
    if invoice.status == "lunas":
        return "lunas"
    if invoice.status == "dispensasi":
        return "dispensasi"
    return "terlambat" if today > invoice.due_date else "belum"


async def _payment(db: AsyncSession, athlete_id: uuid.UUID, today: date) -> HomePaymentOut:
    """Review fix B1 (_payment +29): the old `select(FinanceInvoice)` loaded
    the full ORM row, and FinanceInvoice.athlete/.program/.class_level are
    all `lazy=\"selectin\"` (models/finance.py) — selectin does not consult
    the identity map, so even though this athlete's own row is already
    loaded elsewhere in this request, that whole chain (Athlete's own
    selectin chain included) re-fires from scratch. Nothing below actually
    reads those relationships — only scalar columns — so select them
    directly instead of the mapped entity.
    """
    month_start, _end = _month_bounds(today)
    invoice = (
        await db.execute(
            select(
                FinanceInvoice.id, FinanceInvoice.status, FinanceInvoice.pending_submission_id,
                FinanceInvoice.amount, FinanceInvoice.due_date,
            ).where(FinanceInvoice.athlete_id == athlete_id, FinanceInvoice.period_month == month_start)
        )
    ).first()
    status = _invoice_status(invoice, today)

    reject_reason = None
    if invoice is not None and status in ("belum", "terlambat"):
        reject_reason = (
            await db.execute(
                select(FinancePaymentSubmission.reject_reason)
                .join(FinancePaymentSubmissionInvoice, FinancePaymentSubmissionInvoice.submission_id == FinancePaymentSubmission.id)
                .where(
                    FinancePaymentSubmissionInvoice.invoice_id == invoice.id,
                    FinancePaymentSubmission.status == "ditolak",
                )
                .order_by(FinancePaymentSubmission.created_at.desc())
            )
        ).scalars().first()

    next_due = (
        await db.execute(
            select(FinanceInvoice.due_date).where(
                FinanceInvoice.athlete_id == athlete_id, FinanceInvoice.status == "belum", FinanceInvoice.due_date >= today,
            ).order_by(FinanceInvoice.due_date)
        )
    ).scalars().first()

    return HomePaymentOut(
        has_invoice=invoice is not None, status=status,
        amount=invoice.amount if invoice else None, due_date=invoice.due_date if invoice else None,
        reject_reason=reject_reason, next_due=next_due,
    )


async def _health(db: AsyncSession, athlete: Athlete) -> HomeHealthOut:
    """contract point 5 Data kesehatan: complete = blood_type & doctor both
    filled (deviation, documented in the PR: the contract names the chip
    but not its rule — these are the two fields the design's own sample
    copy names as missing: "Golongan darah & dokter belum diisi")."""
    profile = await family_service._get_or_create_profile(db, athlete.id)
    complete = bool((profile.blood_type or "").strip()) and bool((profile.doctor or "").strip())
    return HomeHealthOut(
        allergy=athlete.allergy, health_condition=athlete.health_condition,
        blood_type=profile.blood_type, doctor=profile.doctor, complete=complete,
    )


async def _subtitle_days(db: AsyncSession, athlete: Athlete) -> list[str]:
    """contract §Backend: weekday short names of the athlete's REGULAR
    program slots — \"regular\" here just means \"the slots of the athlete's
    own assigned program\" (an athlete whose own program happens to be a
    non-billed \"latihan bersama\" offering still shows its days; that
    distinction is next_week's `kind`, not a filter here), matching their
    level or the slot's combined \"semua level\" (class_level_id NULL).
    Shown regardless of gating, same as `program` itself in the header
    (contract point 1: this is profile data, not training data).
    """
    if athlete.program_id is None:
        return []
    stmt = select(ProgramSlot.weekday).where(
        ProgramSlot.program_id == athlete.program_id, ProgramSlot.is_active.is_(True),
    )
    stmt = stmt.where(
        ProgramSlot.class_level_id.is_(None)
        if athlete.level_id is None
        else or_(ProgramSlot.class_level_id.is_(None), ProgramSlot.class_level_id == athlete.level_id)
    )
    weekdays = sorted(set((await db.execute(stmt.distinct())).scalars().all()))
    return [_DAY_ABBR[w] for w in weekdays]


async def _coach_names_by_session(
    db: AsyncSession, sessions: list,
) -> dict[uuid.UUID, str]:
    """session_id -> comma-joined names of its assigned coaches (contract:
    reuse sessions.service._assigned_coach_ids_bulk, same rule Jadwal
    latihan's own `coaches` list already uses — don't reimplement it).

    `sessions` only needs to duck-type TrainingSession's `.id`/
    `.class_level_id`/`.program_id`/`.plan_session_id` attributes —
    `_report_sessions` passes lean column Rows here, not full ORM rows
    (review B1: avoids re-triggering TrainingSession's selectin chain).
    """
    assigned_map = await sessions_service._assigned_coach_ids_bulk(db, sessions)
    coach_ids = set().union(*assigned_map.values()) if assigned_map else set()
    names_by_id: dict[uuid.UUID, str] = {}
    if coach_ids:
        rows = (
            await db.execute(
                select(CoachProfile.id, User.name).join(User, User.id == CoachProfile.user_id)
                .where(CoachProfile.id.in_(coach_ids))
            )
        ).all()
        names_by_id = dict(rows)
    return {
        s.id: ", ".join(sorted(names_by_id.get(cid, "?") for cid in assigned_map.get(s.id, set())))
        for s in sessions
    }


async def _report_sessions(
    db: AsyncSession, athlete: Athlete,
) -> tuple[list[ReportSessionOut], int]:
    """contract §Report sesi: last 3 newest SENT (terkirim) sessions the
    athlete was hadir/telat at (newest LAST, for ‹ › navigation), with each
    scored material's trend against the athlete's own previous score of
    that SAME material — computed over the athlete's FULL scoring history
    (not just the 3 shown), since the previous score may sit in an older,
    un-displayed session. Returns (sessions, materials_scored).

    Review fix B1 (+35 queries here): the old `select(TrainingSession)`
    loaded full ORM rows, and TrainingSession.program/.class_level/etc are
    all `lazy=\"selectin\"` (models/session.py) — selectin ignores the
    identity map, so even 3 rows re-fired the whole Program -> ClassLevel
    -> CoachProfile -> (...) chain from scratch. Only scalar columns are
    read below (plus the id/class_level_id/program_id/plan_session_id
    `_assigned_coach_ids_bulk` needs), so select those columns directly.
    """
    sent_rows = (
        await db.execute(
            select(
                TrainingSession.id, TrainingSession.date, TrainingSession.start_time,
                TrainingSession.note, TrainingSession.class_level_id, TrainingSession.program_id,
                TrainingSession.plan_session_id,
            )
            .join(SessionAttendance, SessionAttendance.session_id == TrainingSession.id)
            .where(
                SessionAttendance.athlete_id == athlete.id,
                SessionAttendance.status.in_(("hadir", "telat")),
                TrainingSession.status == "terkirim",
            )
            .order_by(TrainingSession.date.desc(), TrainingSession.start_time.desc())
            .limit(3)
        )
    ).all()
    shown = list(reversed(sent_rows))  # oldest first, newest last

    score_rows = (
        await db.execute(
            select(SessionScore, TrainingSession.date, TrainingSession.start_time)
            .join(TrainingSession, TrainingSession.id == SessionScore.session_id)
            .where(SessionScore.athlete_id == athlete.id)
            .order_by(TrainingSession.date, TrainingSession.start_time)
        )
    ).all()
    materials_scored = len({score.material_id for score, _d, _t in score_rows})

    if not shown:
        return [], materials_scored

    shown_ids = {s.id for s in shown}
    trend_by_session_material: dict[tuple[uuid.UUID, uuid.UUID], tuple[str, int | None]] = {}
    prev_score: dict[uuid.UUID, int] = {}
    for score, _d, _t in score_rows:
        if score.session_id in shown_ids:
            if score.material_id in prev_score:
                delta = score.score - prev_score[score.material_id]
                trend = "same" if delta == 0 else ("up" if delta > 0 else "down")
            else:
                trend, delta = "new", None
            trend_by_session_material[(score.session_id, score.material_id)] = (trend, delta)
        prev_score[score.material_id] = score.score

    material_ids = {mid for (_sid, mid) in trend_by_session_material}
    material_rows = (
        await db.execute(
            select(CurriculumMaterial.id, CurriculumMaterial.name, CurriculumMaterial.order_index)
            .where(CurriculumMaterial.id.in_(material_ids))
        )
    ).all() if material_ids else []
    material_info = {mid: (name, order_index) for mid, name, order_index in material_rows}

    scores_by_session: dict[uuid.UUID, list[SessionScore]] = {}
    for score, _d, _t in score_rows:
        if score.session_id in shown_ids:
            scores_by_session.setdefault(score.session_id, []).append(score)

    coach_names = await _coach_names_by_session(db, shown)

    out: list[ReportSessionOut] = []
    for session in shown:
        items = []
        session_scores = sorted(
            scores_by_session.get(session.id, []),
            key=lambda sc: material_info.get(sc.material_id, ("?", 0))[::-1],
        )
        for score in session_scores:
            name, _order = material_info.get(score.material_id, ("?", 0))
            trend, delta = trend_by_session_material[(session.id, score.material_id)]
            items.append(ReportSessionItemOut(
                material_id=score.material_id, name=name, score=score.score, trend=trend, delta=delta,
            ))
        note = (session.note or "").strip() or None
        out.append(ReportSessionOut(
            session_id=session.id, date=session.date, coach_name=coach_names.get(session.id, ""),
            note=note, items=items,
        ))
    return out, materials_scored


async def _materials_total(db: AsyncSession, athlete: Athlete) -> int | None:
    """contract §Report sesi footer \"{x}/{y} MATERI\": `y` = materials in
    the athlete's level curriculum. A ClassLevel has no materials of its
    own (models/training.py: \"[a class level] always sits under one tier
    ... That link is how the training planner knows which materials fit a
    class\") — the reliable denominator IS the active CurriculumMaterial
    rows pitched at the level's tier (models/curriculum.py CurriculumMaterial.
    tier_id), which is exactly the link the planner itself uses. Null (no
    denominator) only when the athlete has no level yet.
    """
    if athlete.level is None:
        return None
    return (
        await db.execute(
            select(func.count()).select_from(CurriculumMaterial).where(
                CurriculumMaterial.tier_id == athlete.level.tier_id, CurriculumMaterial.is_active.is_(True),
            )
        )
    ).scalar_one()


def _next_week_kind_label(status: str, billed_monthly: bool) -> tuple[str, str]:
    if status == "diliburkan":
        return "libur", _KIND_LABELS["libur"]
    kind = "regular" if billed_monthly else "bersama"
    return kind, _KIND_LABELS[kind]


async def _week_has_any_session(db: AsyncSession, start: date, end: date) -> bool:
    """Review fix S1: `sessions_service.ensure_week` INSERTs + commits +
    takes row locks inside this GET, and scans every ACTIVE program slot
    club-wide to decide what is missing — worth paying once per week, not
    on every /home request for every family. A cheap club-wide EXISTS
    (not scoped to this athlete: a week that already has ANY session was
    already generated, regardless of who triggered it) decides whether
    that week needs generating at all; a week that already has sessions
    is read-only from here.
    """
    exists = (
        await db.execute(
            select(TrainingSession.id).where(
                TrainingSession.date >= start, TrainingSession.date <= end,
            ).limit(1)
        )
    ).first()
    return exists is not None


async def _next_week_sessions(
    db: AsyncSession, athlete: Athlete, start: date, end: date,
):
    """Lean column equivalent of `family_service._athlete_sessions` for a
    SINGLE athlete — same roster rule (own program, own level or the
    slot's \"semua level\" i.e. class_level_id NULL), same inactive-athlete
    rule (no sessions unless `status == \"active\"`). Deliberately NOT a
    call into `_athlete_sessions` itself (review B1: it returns full
    TrainingSession ORM rows, which re-fires the model's whole
    `lazy=\"selectin\"` chain on every call since selectin skips the
    identity map) — `test_next_week_matches_family_schedule_roster_rule`
    proves this query returns exactly the same sessions /family/schedule
    does for the same athlete/window.
    """
    if athlete.status != "active":
        return []
    stmt = (
        select(
            TrainingSession.date, TrainingSession.start_time, TrainingSession.end_time,
            TrainingSession.status, TrainingSession.cancel_reason, Program.billed_monthly,
        )
        .join(Program, Program.id == TrainingSession.program_id)
        .where(
            TrainingSession.program_id == athlete.program_id,
            TrainingSession.date >= start, TrainingSession.date <= end,
        )
    )
    stmt = stmt.where(
        TrainingSession.class_level_id.is_(None)
        if athlete.level_id is None
        else or_(TrainingSession.class_level_id.is_(None), TrainingSession.class_level_id == athlete.level_id)
    )
    return (await db.execute(stmt.order_by(TrainingSession.date, TrainingSession.start_time))).all()


async def _next_week(db: AsyncSession, athlete: Athlete, today: date) -> NextWeekOut:
    """contract §Jadwal minggu depan: the next WIB Mon-Sun (the week AFTER
    the one `today` sits in), athlete's own sessions via the exact same
    roster rule /family/schedule uses — see `_next_week_sessions`.
    """
    this_monday = today - timedelta(days=today.weekday())
    start = this_monday + timedelta(days=7)
    end = start + timedelta(days=6)

    if not await _week_has_any_session(db, start, end):
        await sessions_service.ensure_week(db, start)

    rows = await _next_week_sessions(db, athlete, start, end)

    out_sessions = []
    for session_date, start_time, end_time, status, cancel_reason, billed_monthly in rows:
        kind, label = _next_week_kind_label(status, billed_monthly)
        out_sessions.append(NextWeekSessionOut(
            date=session_date, start=start_time, end=end_time,
            kind=kind, label=label, cancel_reason=cancel_reason if kind == "libur" else None,
        ))
    return NextWeekOut(start=start, end=end, sessions=out_sessions)


async def get_athlete_home(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> AthleteHomeOut:
    athlete = await family_service._own_athlete(db, user, athlete_id)
    today = club_today()
    gated = athlete.status in _GATED_STATUSES

    report_sessions: list[ReportSessionOut] | None = None
    materials_scored = 0
    materials_total: int | None = None
    next_week: NextWeekOut | None = None
    if not gated:
        report_sessions, materials_scored = await _report_sessions(db, athlete)
        materials_total = await _materials_total(db, athlete)
        next_week = await _next_week(db, athlete, today)

    return AthleteHomeOut(
        today=today, gated=gated, athlete=await _header(db, athlete),
        subtitle_days=await _subtitle_days(db, athlete),
        kpis=None if gated else await _kpis(db, athlete.id, today),
        hours_week=None if gated else await _hours_week(db, athlete.id, today),
        measurement=await _measurement(db, athlete.id),
        payment=await _payment(db, athlete.id, today),
        health=await _health(db, athlete),
        report_sessions=report_sessions,
        materials_scored=materials_scored,
        materials_total=materials_total,
        next_week=next_week,
    )
