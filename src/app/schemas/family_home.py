"""Beranda atlet/orang tua, Tahap A (kontrak beranda-atlet.md) — schemas.

One aggregate response for GET /family/athletes/{id}/home: exactly what the
page needs, nothing the page doesn't render yet (contract §Owner decision:
sections whose data doesn't exist yet are simply absent from the shape, not
present-but-empty) — `kpis`/`hours_week` are null while the athlete is still
`pending`/`trial` (gate, contract point 6); `measurement`/`health`/`payment`
stay populated in that state since they are plain profile/billing data, not
"training" data, and the contract only names KPIs as hidden.

Kept in its own module (not app/schemas/family.py) to minimise merge
conflicts with the parallel Jadwal latihan branch, which is not touching
this file.
"""
import uuid
from datetime import date, time
from typing import Literal

from pydantic import BaseModel

from app.schemas.common import UTCDateTime
from app.schemas.family import CardsOut, ProgramRef


class LevelRef(BaseModel):
    id: uuid.UUID
    name: str
    alias: str | None = None


class CoachRef(BaseModel):
    id: uuid.UUID
    name: str


class AthleteHomeHeaderOut(BaseModel):
    """contract point 1: name, level, program, "sejak {bulan tahun}", class coach.

    `member_since` is the same raw datetime `AthleteSummaryOut`-adjacent
    listings already return (decided_at or created_at) — the frontend
    formats it, this never ships a pre-built Indonesian string.
    """

    id: uuid.UUID
    name: str
    first_name: str
    initials: str
    status: str
    level: LevelRef | None
    program: ProgramRef | None
    coach: CoachRef | None
    member_since: UTCDateTime | None
    cover_photo_id: uuid.UUID | None


class HomeKpisOut(BaseModel):
    """contract point 2 — one KPI row. `attendance_3mo_pct` is the exact same
    number members.attendance_pct_map computes for Anggota (one rule, one
    place); null means no countable session in the 3-month window."""

    sessions_month_attended: int
    sessions_month_total: int  # "dari {n} tercatat"
    races_this_year: int
    attendance_3mo_pct: int | None


class HomeHourBarOut(BaseModel):
    weekday: int  # 0=Senin .. 6=Minggu (WIB)
    date: date
    hours: float


class HomeHoursWeekOut(BaseModel):
    """contract point 3: Mon-Sun WIB bar chart, hours attended (hadir/telat)."""

    bars: list[HomeHourBarOut]  # always 7, Senin..Minggu
    total_hours: float
    week_start: date
    week_end: date


class HomeMeasurementTrendPointOut(BaseModel):
    date: date
    weight_kg: float


class HomeMeasurementOut(BaseModel):
    """contract point 4: last measurement card + 6-month weight trend.

    `latest` is the same CardsOut GET /family/athletes/{id}/measurements
    already returns (contract: reuse existing service functions) — the
    empty state is `has_data=False, latest=None` (contract: "ISI BERAT
    BADAN" only if the measurement page already supports parent input;
    Tahap A ships the read side only, so the frontend decides whether that
    CTA applies).
    """

    has_data: bool
    latest: CardsOut | None
    trend: list[HomeMeasurementTrendPointOut]  # up to 6, oldest first


class HomePaymentOut(BaseModel):
    """contract point 5 Pembayaran: current-WIB-month status for this child.

    `status` is the exact vocabulary PaymentKidOut already uses
    (lunas|menunggu|terlambat|belum|dispensasi|none) — "bukti ditolak" is
    not a separate status (an invoice rejected goes back to `belum`); the
    frontend shows that wording when `reject_reason` is present alongside
    `belum`/`terlambat`, same as the Pembayaran page's active bills do.
    `has_invoice=False` is the "Tagihan pertama terbit ..." empty state the
    Pembayaran page already shows.
    """

    has_invoice: bool
    status: str
    amount: int | None
    due_date: date | None
    reject_reason: str | None
    next_due: date | None  # earliest still-`belum` invoice due_date for this child


class HomeHealthOut(BaseModel):
    """contract point 5 Data kesehatan: allergy/notes + completeness chip.

    `complete` (deviation, documented in the PR/report: the contract names
    the chip but not its rule) is blood_type and doctor both filled — the
    two fields the design's own sample copy calls out by name ("Golongan
    darah & dokter belum diisi").
    """

    allergy: str | None
    health_condition: str | None
    blood_type: str | None
    doctor: str | None
    complete: bool


class ReportSessionItemOut(BaseModel):
    """contract §Report sesi: one scored material row, newest score last-known.

    `trend` compares this score to the athlete's own previous score of the
    SAME material (any earlier session, not necessarily one of the 3 shown)
    — "new" (FE: \"BARU\") when there is no earlier score at all; `delta` is
    null exactly when `trend == \"new\"` (there is nothing to subtract from).
    """

    material_id: uuid.UUID
    name: str
    score: int
    trend: Literal["up", "down", "same", "new"]
    delta: int | None


class ReportSessionOut(BaseModel):
    """contract §Report sesi: one of up to 3 newest SENT (terkirim) sessions
    the athlete was hadir/telat at. `note` is TrainingSession.note, already
    normalised to null when blank (the card hides the \"Catatan coach\" block
    in that case); `coach_name` joins every assigned coach's name (same rule
    as Jadwal latihan's `coaches`), comma-separated.
    """

    session_id: uuid.UUID
    date: date
    coach_name: str
    note: str | None
    items: list[ReportSessionItemOut]


class NextWeekSessionOut(BaseModel):
    """contract §Jadwal minggu depan: one session block of the next WIB
    Mon-Sun. `kind` is "libur" for a diliburkan session (cancel_reason then
    set), else "bersama" when the session's own program is NOT billed
    monthly (Program.billed_monthly == False — contract: "latihan bersama
    (program not billed_monthly)"), else "regular". `label` is the plain
    Indonesian kind name ("Reguler"/"Bersama"/"Libur"); the frontend builds
    the full block text (e.g. \"Reguler 16-18\") by combining this with
    `start`/`end`, so the same hour is never formatted twice.
    """

    date: date
    start: time
    end: time
    kind: Literal["regular", "bersama", "libur"]
    label: str
    cancel_reason: str | None


class NextWeekOut(BaseModel):
    start: date  # Monday of next WIB week
    end: date  # that Sunday
    sessions: list[NextWeekSessionOut]


class AthleteHomeOut(BaseModel):
    today: date
    gated: bool  # True while pending/trial: training sections are null
    athlete: AthleteHomeHeaderOut
    subtitle_days: list[str]  # weekday short names of the athlete's regular program slots
    kpis: HomeKpisOut | None
    hours_week: HomeHoursWeekOut | None
    measurement: HomeMeasurementOut
    payment: HomePaymentOut
    health: HomeHealthOut
    report_sessions: list[ReportSessionOut] | None  # null while gated
    materials_scored: int
    materials_total: int | None  # null when the athlete has no level yet
    next_week: NextWeekOut | None  # null while gated
