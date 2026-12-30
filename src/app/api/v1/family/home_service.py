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

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.family import service as family_service
from app.api.v1.members.service import attendance_pct_map
from app.api.v1.registration.service import club_today
from app.models.family import AthleteRace
from app.models.finance import (
    FinanceInvoice,
    FinancePaymentSubmission,
    FinancePaymentSubmissionInvoice,
)
from app.models.registration import Athlete
from app.models.session import SessionAttendance, TrainingSession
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
)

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
    month_start, _end = _month_bounds(today)
    invoice = (
        await db.execute(
            select(FinanceInvoice).where(FinanceInvoice.athlete_id == athlete_id, FinanceInvoice.period_month == month_start)
        )
    ).scalar_one_or_none()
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


async def get_athlete_home(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> AthleteHomeOut:
    athlete = await family_service._own_athlete(db, user, athlete_id)
    today = club_today()
    gated = athlete.status in _GATED_STATUSES

    return AthleteHomeOut(
        today=today, gated=gated, athlete=await _header(db, athlete),
        kpis=None if gated else await _kpis(db, athlete.id, today),
        hours_week=None if gated else await _hours_week(db, athlete.id, today),
        measurement=await _measurement(db, athlete.id),
        payment=await _payment(db, athlete.id, today),
        health=await _health(db, athlete),
    )
