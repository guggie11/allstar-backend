"""Sesi latihan (4.4) + Dashboard coach (4.1), Tahap 1 (kontrak sesi-latihan.md)."""
import uuid
from datetime import date, time
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import UTCDateTime

SessionStatus = Literal["terjadwal", "berlangsung", "terkirim", "diliburkan"]
AttendanceStatus = Literal["belum", "hadir", "telat", "izin", "alpa"]
CheckinStatus = Literal["hadir", "telat"]


class SessionWeekItem(BaseModel):
    """One chip in the week strip."""

    id: uuid.UUID
    date: date
    start_time: time
    end_time: time
    status: SessionStatus
    class_level_name: str | None
    program_name: str
    venue_name: str | None
    is_mine: bool
    has_materials: bool
    opens_at: UTCDateTime


class SessionWeekOut(BaseModel):
    week_start: date
    items: list[SessionWeekItem]


class SessionCoachOut(BaseModel):
    coach_profile_id: uuid.UUID
    name: str
    masuk_at: UTCDateTime | None
    pulang_at: UTCDateTime | None
    is_me: bool


class SessionMaterialOut(BaseModel):
    material_id: uuid.UUID
    name: str
    minutes: int
    position: int


class SessionScoreOut(BaseModel):
    material_id: uuid.UUID
    score: int | None
    prev_score: int | None


class SessionAthleteOut(BaseModel):
    athlete_id: uuid.UUID
    name: str
    status: AttendanceStatus
    checked_in_at: UTCDateTime | None
    checked_in_by_name: str | None
    izin_reason: str | None
    #: Jadwal latihan (kontrak jadwal-latihan.md): the family's planned-
    #: attendance RSVP ("Konfirmasi hadir") — information only, never a
    #: substitute for the coach's own attendance.
    rsvp: bool
    #: True only while `status == 'izin'` was set by the family, not a coach.
    izin_by_family: bool
    scores: list[SessionScoreOut]
    scores_complete: bool


class SessionDetailOut(BaseModel):
    id: uuid.UUID
    date: date
    start_time: time
    end_time: time
    status: SessionStatus
    class_level_id: uuid.UUID | None
    class_level_name: str | None
    program_id: uuid.UUID
    program_name: str
    venue_name: str | None
    has_materials: bool
    materials: list[SessionMaterialOut]
    coaches: list[SessionCoachOut]
    athletes: list[SessionAthleteOut]
    note: str | None
    incident: bool
    incident_note: str | None
    sent_at: UTCDateTime | None
    sent_by_name: str | None
    opens_at: UTCDateTime
    editable_until: UTCDateTime | None
    is_locked: bool
    can_send: bool
    missing: list[str]
    cancel_reason: str | None
    is_assigned: bool
    can_manage: bool
    my_coach_checked_in: bool
    summary: dict[str, int]


class CheckinIn(BaseModel):
    status: CheckinStatus


class IzinIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class ScoreItemIn(BaseModel):
    material_id: uuid.UUID
    score: int = Field(ge=1, le=5)


class ScoresIn(BaseModel):
    scores: list[ScoreItemIn] = Field(min_length=1)


class NoteIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)
    incident: bool = False
    incident_note: str | None = Field(default=None, max_length=1000)


class CancelIn(BaseModel):
    reason: str = Field(min_length=1, max_length=300)


class DashboardKpiOut(BaseModel):
    active_athletes: int
    attendance_pct_week: float | None
    sessions_sent: int
    sessions_total: int
    #: Tahap 2 §4: new active athletes in the coach's levels in the last 7
    #: days — always present (0 counts as "nothing new", not "no data").
    active_athletes_delta: int
    #: Tahap 2 §4: percentage points vs the previous Mon–Sun week, same
    #: rule as `attendance_pct_week`. Null (hidden by the FE) when the
    #: previous week has no sent session to compare against.
    attendance_pct_week_delta: float | None


class DashboardClassOut(BaseModel):
    class_level_id: uuid.UUID
    name: str
    member_count: int
    attendance_pct_week: float | None


class DashboardScheduleItem(BaseModel):
    session_id: uuid.UUID
    date: date
    start_time: time
    end_time: time
    class_level_name: str | None
    program_name: str
    venue_name: str | None
    status: SessionStatus
    is_today: bool


class DashboardAttentionItem(BaseModel):
    athlete_id: uuid.UUID
    name: str
    #: Tahap 2 §5: "health_letter" (surat sehat) removed — surat sehat no
    #: longer exists in design v8.
    reason: Literal["alpa_3x"]
    detail: str


class DashboardTodayOut(BaseModel):
    """Tahap 2 §1 \"Sesi hari ini\" card: the next upcoming (or currently\n    running) non-diliburkan session today, if any."""

    session_id: uuid.UUID
    status: SessionStatus
    date: date
    start_time: time
    end_time: time
    day_name: str
    program_name: str
    #: "Semua kelas · Swift, Canopus, Sirius" for an all-level session,
    #: else the single level's name (contract §1).
    class_label: str
    venue_name: str | None
    #: Terdaftar: roster size.
    roster_count: int
    #: Konfirmasi hadir: hadir/telat already checked in, PLUS belum-status
    #: athletes with a family RSVP — a running "who we can already count
    #: on" total (contract §1 "define and document").
    confirmed_count: int
    #: Izin: current status == izin (coach- or family-marked, either one).
    izin_count: int
    #: How many roster athletes `POST .../remind` would notify right now
    #: (status belum, no RSVP, no izin) — lets the FE disable "Kirim
    #: pengingat" without re-deriving the remind rule itself.
    remind_eligible_count: int
    #: True once `now >= start_time` (club time) — the moment `remind` and
    #: the design's "SESI HARI INI" framing no longer apply.
    started: bool
    #: Same check-in window as Sesi latihan (`opens_at`/`is_locked`):
    #: false before the window opens or after the 24h post-send lock —
    #: the roster chips below are not clickable either way.
    checkin_open: bool
    #: Why the roster chips below are not clickable right now, or null
    #: when they are (same copy as the Sesi latihan page).
    lock_reason: str | None


class DashboardRosterItem(BaseModel):
    """Tahap 2 §2 \"Absensi malam ini\" row — at most 8, `today.roster_count`\n    is the real total for \"Lihat {n} atlet\"."""

    athlete_id: uuid.UUID
    name: str
    class_level_name: str | None
    #: Kehadiran bulan ini (current calendar month, WIB) — same counting
    #: rule as `members/service.py::attendance_pct_map`, just this month's
    #: window instead of the last 3.
    monthly_pct: int | None
    status: AttendanceStatus
    rsvp: bool
    izin_by_family: bool


class DashboardVenueOut(BaseModel):
    """\"LOKASI LATIHAN\" card (contract §6 deviation: placed on the\n    dashboard, not the global sidebar) — venues from this week's schedule."""

    name: str
    note: str


class DashboardOut(BaseModel):
    kpi: DashboardKpiOut
    classes: list[DashboardClassOut]
    schedule: list[DashboardScheduleItem]
    attention: list[DashboardAttentionItem]
    today_session_id: uuid.UUID | None
    uji_level: dict[str, str | bool]
    today: DashboardTodayOut | None
    roster: list[DashboardRosterItem]
    venues: list[DashboardVenueOut]


class RemindOut(BaseModel):
    sent: int
