"""Jadwal latihan (3.2) — orang tua/atlet (kontrak jadwal-latihan.md)."""
import uuid
from datetime import date, time
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.session import SessionStatus

MyStatus = Literal["none", "konfirmasi", "izin", "hadir", "telat", "alpa"]
IzinReasonCode = Literal["sakit", "sekolah", "keluarga", "lainnya"]


class ScheduleAthleteOut(BaseModel):
    athlete_id: uuid.UUID
    name: str
    initials: str
    program: str
    level: str | None


class ScheduleItemOut(BaseModel):
    session_id: uuid.UUID
    athlete_id: uuid.UUID
    date: date
    start: time
    end: time
    program: str
    level: str | None
    venue: str | None
    coaches: list[str]
    status: SessionStatus
    materials_title: str | None
    my_status: MyStatus
    izin_reason: str | None
    can_act: bool


class NextSessionOut(BaseModel):
    athlete_id: uuid.UUID
    session_id: uuid.UUID | None


class ScheduleOut(BaseModel):
    athletes: list[ScheduleAthleteOut]
    sessions: list[ScheduleItemOut]
    next_session: list[NextSessionOut]


class IzinIn(BaseModel):
    reason: IzinReasonCode
    note: str | None = Field(default=None, max_length=300)


class AttendanceMonthOut(BaseModel):
    month: date  # first day of the month
    hadir: int
    izin: int
    alpa: int
    total: int
    pct: int | None


class AttendanceRecentOut(BaseModel):
    session_id: uuid.UUID
    date: date
    status: Literal["hadir", "telat", "izin", "alpa"]
    izin_reason: str | None


class AttendanceOut(BaseModel):
    hadir: int
    izin: int
    alpa: int
    total: int
    pct: int | None
    meets_level_req: bool
    per_month: list[AttendanceMonthOut]
    recent: list[AttendanceRecentOut]
