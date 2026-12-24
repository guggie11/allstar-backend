"""Training reference data schemas (F-31)."""
import uuid
from datetime import date, time
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, model_validator

from app.schemas.common import UTCDateTime

HEX_COLOR = r"^#[0-9a-fA-F]{6}$"
ProgramKind = Literal["regular", "private", "seasonal", "event"]


# ── Shared ─────────────────────────────────────────────────────────────────


class ReferenceResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    order_index: int
    is_active: bool
    #: How many rows point at this one; >0 means it can only be switched off.
    used: int = 0
    created_at: UTCDateTime
    updated_at: UTCDateTime

    model_config = {"from_attributes": True}


class _Write(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=300)
    order_index: int | None = Field(default=None, ge=0)
    is_active: bool | None = None


class _Create(_Write):
    name: str = Field(min_length=1, max_length=100)


# ── Disciplines and tiers (name + colour) ──────────────────────────────────


class ColoredResponse(ReferenceResponse):
    color: str | None = None


class ColoredCreate(_Create):
    color: str | None = Field(default=None, pattern=HEX_COLOR)


class ColoredUpdate(_Write):
    color: str | None = Field(default=None, pattern=HEX_COLOR)


# ── Venues ─────────────────────────────────────────────────────────────────


class VenueResponse(ReferenceResponse):
    address: str | None = None


class VenueCreate(_Create):
    address: str | None = Field(default=None, max_length=300)


class VenueUpdate(_Write):
    address: str | None = Field(default=None, max_length=300)


# ── Class levels ───────────────────────────────────────────────────────────


class CoachRef(BaseModel):
    id: uuid.UUID
    name: str

    model_config = {"from_attributes": True}


class ClassLevelResponse(ReferenceResponse):
    tier_id: uuid.UUID
    capacity: int | None = None
    alias: str | None = None
    sessions_per_month: int | None = Field(default=None, ge=1, le=31)
    #: Every coach this level has, in the order they were given it
    #: (class_levels.head_coach_id no longer exists — decision 2).
    coaches: list[CoachRef] = []
    discipline_ids: list[uuid.UUID] = []
    promo_attendance_pct: int = 80
    promo_material_pct: int = 100
    promo_min_months: int = 4
    promo_exam: bool = True
    #: Athletes with status active and this level_id (contract §Kelas).
    member_count: int = 0
    #: "Jadwal program terkait" on the level card (design line ~505): each
    #: active program this level is in, with ITS OWN schedule text — a
    #: level with "Jam berbeda" shows its own time, not the program's.
    program_schedules: list["LevelProgramSchedule"] = []
    #: Design "Program (bisa lebih dari satu)" toggles on the Level form —
    #: every program (active or not) this level currently belongs to.
    program_ids: list[uuid.UUID] = []


class LevelProgramSchedule(BaseModel):
    program_id: uuid.UUID
    program_name: str
    #: e.g. "Sab & Min 10:00–12:00 · Lucky Square Lt. 5" for a level with an
    #: exception, same text as the program's own when there is none.
    text: str


class _Promotion(BaseModel):
    """Move-up requirements; omitted = untouched (or the default on create)."""

    promo_attendance_pct: int | None = Field(default=None, ge=0, le=100)
    promo_material_pct: int | None = Field(default=None, ge=0, le=100)
    promo_min_months: int | None = Field(default=None, ge=0, le=60)
    promo_exam: bool | None = None


class ClassLevelCreate(_Create, _Promotion):
    tier_id: uuid.UUID
    capacity: int | None = Field(default=None, ge=1, le=500)
    alias: str | None = Field(default=None, max_length=40)
    sessions_per_month: int | None = Field(default=None, ge=1, le=31)
    #: Coach profile ids, in the order they should be given to this level.
    coach_ids: list[uuid.UUID] = []
    discipline_ids: list[uuid.UUID] = []
    #: Design "Program" toggles: programs this level joins on creation.
    #: Joining a schedule-managed program creates the level's slots (program
    #: time, no override) — kontrak kelola-pelatihan-v7.md §1.
    program_ids: list[uuid.UUID] = []


class ClassLevelUpdate(_Write, _Promotion):
    tier_id: uuid.UUID | None = None
    capacity: int | None = Field(default=None, ge=1, le=500)
    alias: str | None = Field(default=None, max_length=40)
    sessions_per_month: int | None = Field(default=None, ge=1, le=31)
    #: Omitted = untouched; a list replaces the full set, in the given order.
    coach_ids: list[uuid.UUID] | None = None
    discipline_ids: list[uuid.UUID] | None = None
    #: Omitted = untouched; a list replaces the full set. Leaving a program
    #: deactivates/deletes the level's slots there (kontrak §0 safety); it
    #: is refused (409) while the level still has ACTIVE members in that
    #: program — they must move program first.
    program_ids: list[uuid.UUID] | None = None


# ── Programs ───────────────────────────────────────────────────────────────


class SlotIn(BaseModel):
    weekday: int = Field(ge=0, le=6)
    start_time: time
    end_time: time
    venue_id: uuid.UUID | None = None
    class_level_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _ends_after_start(self):
        if self.end_time <= self.start_time:
            raise ValueError("Jam selesai harus setelah jam mulai")
        return self


def _assert_no_duplicate_slot_keys(slots: list[SlotIn]) -> None:
    """kontrak kelola-pelatihan-v7.md §0/§B1: two slots sharing (weekday,
    class_level_id) would both keep generating a session every week — the
    upsert-in-place in `_apply_slots_safely` keys on exactly that pair and
    has no way to tell them apart, so the loser never gets cleaned up."""
    seen = set()
    for s in slots:
        key = (s.weekday, s.class_level_id)
        if key in seen:
            day = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"][s.weekday]
            raise ValueError(
                f"Ada dua slot untuk hari {day} dengan level yang sama — gabungkan atau hapus salah satunya"
            )
        seen.add(key)


class SlotResponse(SlotIn):
    id: uuid.UUID
    is_active: bool = True

    model_config = {"from_attributes": True}


# ── Program schedule (design form + per-level exceptions, kontrak
# kelola-pelatihan-v7.md §1) — the shape the FE builder sends/receives
# instead of computing raw slots itself. ───────────────────────────────────


class ScheduleOverrideIn(BaseModel):
    """\"Jam berbeda untuk level tertentu\": one level's own start/end."""

    class_level_id: uuid.UUID
    start_time: time
    end_time: time

    @model_validator(mode="after")
    def _ends_after_start(self):
        if self.end_time <= self.start_time:
            raise ValueError("Jam selesai harus setelah jam mulai")
        return self


class ScheduleIn(BaseModel):
    #: Weekdays the program meets (0=Senin..6=Minggu); empty = no fixed days.
    days: list[int] = Field(default_factory=list, max_length=7)
    #: None (with by_appointment off) = no fixed schedule, same as empty days.
    start_time: time | None = None
    end_time: time | None = None
    venue_id: uuid.UUID | None = None
    #: "Satu sesi bersama semua level": one combined slot per day (NULL level).
    together: bool = False
    #: "Sesuai janji": Privat/Fun Holiday/Street Rolling style — no slots at all.
    by_appointment: bool = False
    #: Per-level exceptions; ignored when together is on (there is one slot,
    #: shared by every level, so there is nothing to override).
    overrides: list[ScheduleOverrideIn] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _ends_after_start(self):
        if self.start_time is not None and self.end_time is not None and self.end_time <= self.start_time:
            raise ValueError("Jam selesai harus setelah jam mulai")
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError("Jam mulai dan jam selesai harus diisi berdua, atau dikosongkan berdua")
        seen = set()
        for o in self.overrides:
            if o.class_level_id in seen:
                raise ValueError("Ada level yang punya lebih dari satu jam berbeda dalam satu permintaan")
            seen.add(o.class_level_id)
        return self


class ScheduleOut(BaseModel):
    days: list[int] = []
    start_time: time | None = None
    end_time: time | None = None
    venue_id: uuid.UUID | None = None
    together: bool = False
    by_appointment: bool = False
    overrides: list[ScheduleOverrideIn] = []
    #: e.g. "Sab & Min 10:00–14:00 · Lucky Square Lt. 5", design/board 5.3 §Program.
    text: str = "Tanpa jadwal tetap"


class ProgramResponse(ReferenceResponse):
    kind: str
    #: Keuangan Tahap 1 — Tarif: whether the tariff matrix prices this
    #: program at all (contract tarif.md, owner fix: "Latihan bersama semua
    #: level" is regular but not billed separately).
    billed_monthly: bool
    #: Classes that may join, in ladder order.
    level_ids: list[uuid.UUID] = []
    #: Raw slot rows (every level's slot, inactive ones included) — kept for
    #: callers that still read individual slots (Pelatihan studio, Sesi
    #: latihan generation); most FE callers want `schedule`/`schedule_text`.
    slots: list[SlotResponse] = []
    schedule: ScheduleOut = Field(default_factory=ScheduleOut)
    schedule_text: str = "Tanpa jadwal tetap"


class ProgramCreate(_Create):
    kind: ProgramKind = "regular"
    #: Omitted = derived from `kind` (regular/private -> True, else False —
    #: contract tarif.md owner fix). Given = used as-is, e.g. to mark a new
    #: "Latihan bersama" style regular program as not billed separately.
    billed_monthly: bool | None = None
    level_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    #: Design form shape (days/start/end/venue/together/overrides) — backend
    #: turns it into slots (kontrak kelola-pelatihan-v7.md §1). Omitted/the
    #: legacy `slots` list both mean "no fixed schedule yet".
    schedule: ScheduleIn | None = None
    #: Deprecated raw shape, kept for existing callers that still build
    #: slots themselves; ignored when `schedule` is given.
    slots: list[SlotIn] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def _no_duplicate_slot_keys(self):
        _assert_no_duplicate_slot_keys(self.slots)
        return self


class ProgramUpdate(_Write):
    kind: ProgramKind | None = None
    #: Omitted = untouched (Kelola pelatihan can toggle this later; contract
    #: tarif.md owner fix — e.g. flip "Latihan bersama semua level" off, or
    #: mark a new seasonal program as billed after all).
    billed_monthly: bool | None = None
    #: Omitted = untouched. A list replaces the set. A level added/removed
    #: here also adds/removes that level's slot automatically, following
    #: the program's current schedule (kontrak kelola-pelatihan-v7.md §1).
    level_ids: list[uuid.UUID] | None = Field(default=None, max_length=100)
    #: Omitted = untouched. Given = upserted in place: matched by
    #: (weekday, class_level_id), never a blind replace (kontrak
    #: kelola-pelatihan-v7.md §0 — a removed slot with sessions is
    #: deactivated, not deleted).
    schedule: ScheduleIn | None = None
    #: Deprecated raw shape; ignored when `schedule` is given.
    slots: list[SlotIn] | None = Field(default=None, max_length=30)

    @model_validator(mode="after")
    def _no_duplicate_slot_keys(self):
        if self.slots is not None:
            _assert_no_duplicate_slot_keys(self.slots)
        return self


# ── Coaches (design v3, board 10) ──────────────────────────────────────────

CoachPosition = Literal["head_coach", "coach", "assistant"]
CoachStatus = Literal["active", "leave", "inactive"]


class CertificationResponse(BaseModel):
    id: uuid.UUID
    name: str
    valid_until: date | None = None

    model_config = {"from_attributes": True}


class CertificationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    valid_until: date | None = None


class CoachProfileResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    name: str
    email: str
    avatar: str | None = None
    #: Account state: "pending" until the invitation is accepted.
    account_status: str
    #: True once the underlying account has been soft-deleted (Users & akses).
    account_deleted: bool = False
    position: CoachPosition
    status: CoachStatus
    specialization: str | None = None
    phone: str | None = None
    experience: str | None = None
    bio: str | None = None
    joined_year: int | None = None
    is_public: bool
    public_order: int
    discipline_ids: list[uuid.UUID]
    program_ids: list[uuid.UUID]
    #: Class levels this coach has (class_level_coaches, decision 2).
    level_ids: list[uuid.UUID]
    certifications: list[CertificationResponse]
    note: str | None = None
    #: Levels an assistant stands in on (position == "assistant" only).
    assisted_level_ids: list[uuid.UUID] = []


class _CoachFields(BaseModel):
    position: CoachPosition | None = None
    status: CoachStatus | None = None
    specialization: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=30)
    experience: str | None = Field(default=None, max_length=100)
    bio: str | None = Field(default=None, max_length=2000)
    joined_year: int | None = Field(default=None, ge=1990, le=2100)


class CoachCreate(_CoachFields):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    position: CoachPosition = "coach"
    status: CoachStatus = "active"


class CoachUpdate(_CoachFields):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    is_public: bool | None = None
    discipline_ids: list[uuid.UUID] | None = None
    program_ids: list[uuid.UUID] | None = None
    #: The full set this coach should lead; a level led by someone else moves here.
    level_ids: list[uuid.UUID] | None = None
    note: str | None = Field(default=None, max_length=500)
    #: Only accepted when the (resulting) position is "assistant".
    assisted_level_ids: list[uuid.UUID] | None = None


class CoachCreated(BaseModel):
    coach: CoachProfileResponse
    #: False when the invitation email could not be sent (no mail server).
    invite_sent: bool
    #: Shown once, only when the email was not sent, so it can be passed on by hand.
    invite_link: str | None = None


class PublicOrder(BaseModel):
    coach_ids: list[uuid.UUID]


# ── Training plans (Pelatihan studio, F-33) ───────────────────────────────

PlanStatus = Literal["draft", "published"]


class PlanItemIn(BaseModel):
    material_id: uuid.UUID
    minutes: int = Field(ge=1, le=600)


class PlanItemOut(PlanItemIn):
    id: uuid.UUID

    model_config = {"from_attributes": True}


class PlanSessionIn(BaseModel):
    date: date
    start_time: time
    end_time: time
    venue_id: uuid.UUID | None = None
    coach_ids: list[uuid.UUID] = Field(default_factory=list, max_length=10)
    items: list[PlanItemIn] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def _ends_after_start(self):
        if self.end_time <= self.start_time:
            raise ValueError("Jam selesai harus setelah jam mulai")
        return self


class PlanSessionOut(BaseModel):
    id: uuid.UUID
    date: date
    start_time: time
    end_time: time
    venue_id: uuid.UUID | None = None
    coach_ids: list[uuid.UUID]
    items: list[PlanItemOut]

    model_config = {"from_attributes": True}


class PlanCreate(BaseModel):
    class_level_id: uuid.UUID
    program_id: uuid.UUID
    #: Any day of the month; stored as its first day.
    month: date
    discipline_id: uuid.UUID | None = None


class PlanSave(BaseModel):
    """The whole plan as the studio holds it; sessions are replaced."""

    discipline_id: uuid.UUID | None = None
    sessions: list[PlanSessionIn] = Field(max_length=62)


class PlanOut(BaseModel):
    id: uuid.UUID
    class_level_id: uuid.UUID
    program_id: uuid.UUID
    month: date
    discipline_id: uuid.UUID | None = None
    status: PlanStatus
    published_at: UTCDateTime | None = None
    updated_at: UTCDateTime
    sessions: list[PlanSessionOut]

    model_config = {"from_attributes": True}


class PlanSummary(BaseModel):
    id: uuid.UUID
    class_level_id: uuid.UUID
    program_id: uuid.UUID
    month: date
    discipline_id: uuid.UUID | None = None
    status: PlanStatus
    sessions_total: int
    sessions_filled: int
    updated_at: UTCDateTime


class SlotSession(BaseModel):
    """A session the program's slots give a class in a month (step 1 preview)."""

    date: date
    start_time: time
    end_time: time
    venue_id: uuid.UUID | None = None


# ── Pegawai (design v6, board 5.4) ──────────────────────────────────────────

StaffJob = Literal["admin_ops", "social_media", "cleaning", "other"]
StaffStatus = Literal["active", "leave", "inactive"]


class StaffDocumentResponse(BaseModel):
    id: uuid.UUID
    name: str
    valid_until: date | None = None

    model_config = {"from_attributes": True}


class StaffDocumentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    valid_until: date | None = None


class StaffAccount(BaseModel):
    user_id: uuid.UUID
    email: str
    account_status: str
    role_names: list[str]
    #: True once the underlying account has been soft-deleted (Users & akses).
    deleted: bool = False


class StaffResponse(BaseModel):
    id: uuid.UUID
    name: str
    job: StaffJob
    duties: str | None = None
    phone: str | None = None
    work_hours: str | None = None
    status: StaffStatus
    joined_year: int | None = None
    note: str | None = None
    documents: list[StaffDocumentResponse]
    account: StaffAccount | None = None
    #: Set only right after create/update linked a brand-new account.
    #: False when the invitation email could not be sent (no mail server).
    invite_sent: bool | None = None
    #: Shown once, only when the email was not sent, so it can be passed on by hand.
    invite_link: str | None = None


class _StaffFields(BaseModel):
    job: StaffJob | None = None
    duties: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=30)
    work_hours: str | None = Field(default=None, max_length=100)
    status: StaffStatus | None = None
    joined_year: int | None = Field(default=None, ge=1990, le=2100)
    note: str | None = Field(default=None, max_length=500)
    #: Omitted = untouched; null or "" = lepas tautan akun.
    account_email: str | None = Field(default=None, max_length=150)


class StaffCreate(_StaffFields):
    name: str = Field(min_length=1, max_length=100)
    job: StaffJob
    status: StaffStatus = "active"


class StaffUpdate(_StaffFields):
    name: str | None = Field(default=None, min_length=1, max_length=100)
