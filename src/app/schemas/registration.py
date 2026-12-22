"""Self-service registration schemas (design v4 board 09)."""
import re
import uuid
from datetime import date, time
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.models.registration import REJECT_REASONS
from app.schemas.auth import RegisterRequest
from app.schemas.common import UTCDateTime

_PHONE = re.compile(r"^08\d{8,11}$")
#: Alias so an Optional field literally named `date` (CapacityIn, ScheduleIn below)
#: does not shadow the `date` type in its own forward-ref evaluation (its
#: pydantic-assigned default makes `date` a class attribute of the same name).
_Date = date


def normalize_phone(value: str) -> str:
    """'+62 812-3456-7890' -> '081234567890'. Raises ValueError when it is not a mobile number."""
    digits = re.sub(r"\D", "", value or "")
    if digits.startswith("62"):
        digits = "0" + digits[2:]
    if not _PHONE.match(digits):
        raise ValueError("Nomor handphone diawali 08, 10–13 angka.")
    return digits


def full_name(value: str) -> str:
    value = " ".join((value or "").split())
    if len(value) < 3 or len(value) > 100:
        raise ValueError("Isi nama lengkap.")
    return value


def _clean(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


class AccountCreate(RegisterRequest):
    """Step 1, Akun. The password rules are the app's own (RegisterRequest)."""

    kind: Literal["parent", "self"]
    phone: str
    relation: Literal["Ayah", "Ibu"] | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return full_name(v)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)

    @model_validator(mode="after")
    def _relation(self) -> "AccountCreate":
        if self.kind == "parent" and self.relation is None:
            raise ValueError("Pilih hubungan dengan anak.")
        if self.kind == "self":
            self.relation = None
        return self


class GoogleAccountCreate(BaseModel):
    """Step 1 with Google: name and email came from Google, no password."""

    kind: Literal["parent", "self"]
    name: str
    phone: str
    relation: Literal["Ayah", "Ibu"] | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return full_name(v)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)

    @model_validator(mode="after")
    def _relation(self) -> "GoogleAccountCreate":
        if self.kind == "parent" and self.relation is None:
            raise ValueError("Pilih hubungan dengan anak.")
        if self.kind == "self":
            self.relation = None
        return self


class GoogleSignupOut(BaseModel):
    email: EmailStr
    name: str


class AccountUpdate(BaseModel):
    name: str | None = None
    phone: str | None = None
    relation: Literal["Ayah", "Ibu"] | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return None if v is None else full_name(v)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str | None) -> str | None:
        return None if v is None else normalize_phone(v)


class AthleteIn(BaseModel):
    """Step 2, Data anak (or Data diri). Saved whole; the form checks it before saving."""

    name: str
    birth_date: date
    sex: Literal["L", "P"]
    experience: Literal["none", "self_taught", "club"]
    previous_club: str | None = Field(default=None, max_length=100)
    gear: Literal["complete", "skates_only", "advice"]
    health_condition: str | None = Field(default=None, max_length=1000)
    allergy: str | None = Field(default=None, max_length=1000)
    injury: str | None = Field(default=None, max_length=1000)
    emergency_same_as_account: bool = True
    emergency_name: str | None = Field(default=None, max_length=100)
    emergency_phone: str | None = None
    program_id: uuid.UUID
    #: Tahap B owner decision 3: "Sudah member ALLSTAR" + "Level terakhir".
    former_member: bool = False
    former_level_id: uuid.UUID | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return full_name(v)

    @field_validator("previous_club", "health_condition", "allergy", "injury", "emergency_name")
    @classmethod
    def _optional(cls, v: str | None) -> str | None:
        return _clean(v)

    @field_validator("emergency_phone")
    @classmethod
    def _ec_phone(cls, v: str | None) -> str | None:
        v = _clean(v)
        return None if v is None else normalize_phone(v)

    @model_validator(mode="after")
    def _rules(self) -> "AthleteIn":
        if self.experience == "club" and not self.previous_club:
            raise ValueError("Sebutkan nama klub sebelumnya.")
        if self.experience != "club":
            self.previous_club = None
        if self.emergency_same_as_account:
            self.emergency_name = None
            self.emergency_phone = None
        elif not self.emergency_name or len(self.emergency_name) < 3 or not self.emergency_phone:
            raise ValueError("Isi nama dan nomor kontak darurat.")
        if not self.former_member:
            self.former_level_id = None
        elif self.former_level_id is None:
            raise ValueError("Pilih level terakhir.")
        return self


class SubmitIn(BaseModel):
    """Step 3 and 4: the consents, given once for every athlete being sent."""

    rules: bool
    risk: bool
    data: bool
    media: bool = False


class ProgramOption(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    schedule: str


class ParentTrialOut(BaseModel):
    """Shown on /registration/me only while the athlete is in jadwal/asesmen."""

    date: date
    start: time
    end: time
    venue: str | None
    coach_name: str | None


class ParentDecisionOut(BaseModel):
    """Shown on /registration/me only once declined."""

    reason: str
    note: str | None


class AthleteOut(BaseModel):
    id: uuid.UUID
    is_self: bool
    name: str
    birth_date: date
    age: int
    age_category: str
    sex: str
    experience: str
    previous_club: str | None
    gear: str
    health_condition: str | None
    allergy: str | None
    injury: str | None
    emergency_same_as_account: bool
    emergency_name: str | None
    emergency_phone: str | None
    program_id: uuid.UUID
    program_name: str
    status: str
    reg_no: str | None
    submitted_at: UTCDateTime | None
    media_consent: bool
    trial: ParentTrialOut | None = None
    decision: ParentDecisionOut | None = None
    report: "ParentReportOut | None" = None
    former_member: bool = False
    former_level_id: uuid.UUID | None = None
    former_level: "LevelRef | None" = None


class RegistrationOut(BaseModel):
    kind: str
    name: str
    email: EmailStr
    phone: str
    relation: str | None
    email_verified: bool
    athletes: list[AthleteOut]


# ─────────────────────────────────────────────────────────────────────────
# Admin registration review — Tahap A (pendaftaran-a-api.md)
# ─────────────────────────────────────────────────────────────────────────

Stage = Literal["baru", "jadwal", "asesmen", "keputusan", "selesai"]


class ProgramRef(BaseModel):
    id: uuid.UUID
    name: str


class ListTrialOut(BaseModel):
    date: date
    start: time
    end: time
    venue: str | None
    contacted: bool


class AdminRegistrationItem(BaseModel):
    id: uuid.UUID
    reg_no: str
    name: str
    age: int
    age_category: str
    program: ProgramRef
    parent_name: str
    stage: Stage
    status: str
    submitted_at: UTCDateTime
    waiting_days: int
    trial: ListTrialOut | None
    decision_reason: str | None
    former_member: bool
    report_published_at: UTCDateTime | None


class Counts(BaseModel):
    semua: int
    baru: int
    jadwal: int
    asesmen: int
    keputusan: int
    selesai: int
    baru_menunggu_2_hari: int


class AdminRegistrationList(BaseModel):
    items: list[AdminRegistrationItem]
    counts: Counts
    total: int
    page: int
    per_page: int


class ParentRef(BaseModel):
    name: str
    relation: str | None
    phone: str
    email: EmailStr
    kind: str


class FamilyMemberAdminOut(BaseModel):
    user_id: uuid.UUID
    name: str
    relation: str | None
    email: EmailStr
    is_owner: bool


class FamilyInvitationAdminOut(BaseModel):
    email: EmailStr
    relation: str
    expires_at: UTCDateTime


class FamilyAdminOut(BaseModel):
    members: list[FamilyMemberAdminOut]
    invitation: FamilyInvitationAdminOut | None


class ChecksOut(BaseModel):
    data: bool
    setuju: bool
    kontak: bool
    sehat: bool


class CoachRef(BaseModel):
    id: uuid.UUID
    name: str
    specialization: str | None


class TrialDetailOut(BaseModel):
    session_id: uuid.UUID
    date: date
    start: time
    end: time
    venue: str | None
    coach: CoachRef | None
    contacted: bool
    attended: bool | None
    absences: int
    scheduled_at: UTCDateTime | None


class DecisionOut(BaseModel):
    reason: str
    note: str | None
    decided_at: UTCDateTime | None
    decided_by_name: str | None


class AdminRegistrationDetail(BaseModel):
    id: uuid.UUID
    reg_no: str
    name: str
    birth_date: date
    age: int
    age_category: str
    sex: str
    program: dict  # {id, name, kind}
    experience: str
    previous_club: str | None
    gear: str
    health_condition: str | None
    allergy: str | None
    injury: str | None
    emergency_same_as_account: bool
    emergency_name: str | None
    emergency_phone: str | None
    media_consent: bool
    submitted_at: UTCDateTime
    waiting_days: int
    stage: Stage
    status: str
    parent: ParentRef
    checks: ChecksOut
    trial: TrialDetailOut | None
    decision: DecisionOut | None
    family: FamilyAdminOut
    former_member: bool
    former_level: "LevelRef | None"
    assessment: "AssessmentOut | None"
    placement: "PlacementOut | None"


class ChecksIn(BaseModel):
    data: bool
    setuju: bool
    kontak: bool
    sehat: bool


class TrialSlotItem(BaseModel):
    key: str
    program_slot_id: uuid.UUID | None
    date: date
    weekday: int
    start: time
    end: time
    venue: str | None
    level_name: str | None
    capacity: int
    booked: int
    full: bool
    custom: bool = False
    trial_session_id: uuid.UUID | None = None


class VenueOut(BaseModel):
    """Active training_venues for the 'Tambah slot' venue dropdown."""

    id: uuid.UUID
    name: str


class TrialSessionCreate(BaseModel):
    """POST /trial-sessions — a custom trial slot (pendaftaran-slot-khusus.md)."""

    date: date
    start: time
    end: time
    venue_id: uuid.UUID
    capacity: int = Field(default=6, ge=1, le=30)


class CapacityIn(BaseModel):
    program_slot_id: uuid.UUID | None = None
    date: _Date | None = None
    trial_session_id: uuid.UUID | None = None
    capacity: int = Field(ge=1, le=30)

    @model_validator(mode="after")
    def _one_target(self) -> "CapacityIn":
        custom = self.trial_session_id is not None
        program = self.program_slot_id is not None and self.date is not None
        if custom == program:
            raise ValueError("Isi trial_session_id, atau program_slot_id dan date — salah satu saja.")
        return self


class ScheduleIn(BaseModel):
    program_slot_id: uuid.UUID | None = None
    date: _Date | None = None
    trial_session_id: uuid.UUID | None = None
    coach_id: uuid.UUID
    contacted: bool = False

    @model_validator(mode="after")
    def _one_target(self) -> "ScheduleIn":
        custom = self.trial_session_id is not None
        program = self.program_slot_id is not None and self.date is not None
        if custom == program:
            raise ValueError("Isi trial_session_id, atau program_slot_id dan date — salah satu saja.")
        return self


class TrialContactIn(BaseModel):
    contacted: bool


class AttendanceIn(BaseModel):
    attended: bool


class RejectIn(BaseModel):
    reason: str
    note: str | None = None

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        if v not in REJECT_REASONS:
            raise ValueError("Pilih alasan penolakan yang tersedia.")
        return v

    @model_validator(mode="after")
    def _note_required_for_lainnya(self) -> "RejectIn":
        note = (self.note or "").strip()
        if self.reason == "Lainnya" and not note:
            raise ValueError("Isi catatan untuk alasan \"Lainnya\".")
        self.note = note or None
        return self


class CoachOut(BaseModel):
    id: uuid.UUID
    name: str
    specialization: str | None
    position: str


# ─────────────────────────────────────────────────────────────────────────
# Tahap B — asesmen, penempatan & keputusan, laporan
# ─────────────────────────────────────────────────────────────────────────

class LevelRef(BaseModel):
    id: uuid.UUID
    name: str


class LevelOut(BaseModel):
    """GET /registration/levels (public) and GET /admin/registrations/levels."""

    id: uuid.UUID
    name: str
    order: int


class TierRef(BaseModel):
    id: uuid.UUID
    name: str
    order: int


class DisciplineRef(BaseModel):
    id: uuid.UUID
    name: str


class AssessmentMaterialOut(BaseModel):
    id: uuid.UUID
    name: str
    hint: str | None
    tier: TierRef
    subcategory: str
    top: Literal["teknik", "trik"]
    disciplines: list[DisciplineRef]


class ScoreIn(BaseModel):
    material_id: uuid.UUID
    score: int = Field(ge=1, le=5)


class AssessmentIn(BaseModel):
    """PUT /{id}/assessment."""

    scores: list[ScoreIn] = Field(min_length=1, max_length=40)
    gear_safe: bool
    note: str

    @field_validator("scores")
    @classmethod
    def _unique_materials(cls, v: list[ScoreIn]) -> list[ScoreIn]:
        if len(v) != len({s.material_id for s in v}):
            raise ValueError("Trik tidak boleh dinilai dua kali.")
        return v

    @field_validator("note")
    @classmethod
    def _note(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("Tulis catatan coach untuk orang tua.")
        if len(v) > 1000:
            raise ValueError("Catatan maksimal 1000 karakter.")
        return v

    @model_validator(mode="after")
    def _not_empty(self) -> "AssessmentIn":
        if not self.scores:
            raise ValueError("Pilih minimal satu trik untuk dinilai.")
        return self


class AssessmentScoreOut(BaseModel):
    material_id: uuid.UUID | None
    name: str
    tier_name: str
    score: int


class AssessmentOut(BaseModel):
    coach_name: str | None
    gear_safe: bool
    note: str
    assessed_at: UTCDateTime | None
    avg: float | None
    suggested_level: LevelRef | None
    scores: list[AssessmentScoreOut]


class DecisionIn(BaseModel):
    """POST /{id}/decision."""

    decision: Literal["terima", "tolak"]
    level_id: uuid.UUID | None = None
    reason: str | None = None
    note: str | None = Field(default=None, max_length=1000)

    @field_validator("note")
    @classmethod
    def _note(cls, v: str | None) -> str | None:
        return _clean(v)

    @model_validator(mode="after")
    def _rules(self) -> "DecisionIn":
        if self.decision == "terima":
            if self.level_id is None:
                raise ValueError("Pilih level awal.")
            self.reason = None
        else:
            if not self.reason or self.reason not in REJECT_REASONS:
                raise ValueError("Pilih alasan penolakan yang tersedia.")
            self.level_id = None
        return self


class ReportCalledIn(BaseModel):
    called: bool


class FirstSessionOut(BaseModel):
    date: date
    start: time
    end: time
    venue: str | None


class PlacementOptionOut(BaseModel):
    """Preview for each active class level, for the radiogroup in step 4 —
    before a decision is saved (and kept, harmlessly, after)."""

    level_id: uuid.UUID
    class_schedule: str | None
    first_session: FirstSessionOut | None


class PlacementOut(BaseModel):
    decision: Literal["terima", "tolak"] | None
    level: LevelRef | None
    reason: str | None
    note: str | None
    first_session: FirstSessionOut | None
    class_schedule: str | None
    report_published_at: UTCDateTime | None
    report_called: bool
    level_change: Literal["tetap", "naik", "turun"] | None
    options: list[PlacementOptionOut]


class ParentReportScoreOut(BaseModel):
    """registration/me athletes[].report.scores[] — no material ids to the parent."""

    name: str
    tier_name: str
    score: int


class ParentReportOut(BaseModel):
    """registration/me athletes[].report — only present once published."""

    result: Literal["diterima", "ditolak"]
    level: str | None
    program: str | None
    first_session: FirstSessionOut | None
    coach_name: str | None
    scores: list[ParentReportScoreOut]
    note: str | None
    reason: str | None
    advice: str | None


AthleteOut.model_rebuild()
AdminRegistrationDetail.model_rebuild()
