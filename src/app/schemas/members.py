"""Anggota (Kelas + Anggota Tahap 1, kontrak kelas-anggota.md)."""
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import UTCDateTime

MemberStatus = Literal["active", "cuti", "nonaktif"]
#: What an admin may set directly; "active" also covers "aktifkan lagi".
StatusChange = Literal["active", "cuti", "nonaktif"]
MemberEventKind = Literal["status", "level", "program", "coach"]
#: Current-month iuran chip (kontrak kelola-iuran.md §API): "dibekukan" for
#: cuti/nonaktif regardless of any invoice that may exist, "none" for an
#: active member with no invoice this month (e.g. before February 2027).
MemberInvoiceStatus = Literal["lunas", "belum", "terlambat", "dispensasi", "dibekukan", "none"]


class MemberLevelRef(BaseModel):
    id: uuid.UUID
    name: str
    alias: str | None = None


class MemberProgramRef(BaseModel):
    id: uuid.UUID
    name: str


class MemberCoachRef(BaseModel):
    id: uuid.UUID
    name: str


class MemberListItem(BaseModel):
    id: uuid.UUID
    reg_no: str | None
    name: str
    age: int
    sex: str
    is_self: bool
    parent_name: str | None
    phone: str | None
    level: MemberLevelRef | None
    program: MemberProgramRef | None
    coach: MemberCoachRef | None
    status: MemberStatus
    since: UTCDateTime
    #: Hadir% over the last 3 months (contract anggota-hadir.md), computed by
    #: the backend for every member including nonaktif — the frontend is the
    #: one that shows "—" for nonaktif/null, not this field.
    attendance_pct: int | None = None
    #: This month's iuran chip (kontrak kelola-iuran.md §API), computed by
    #: the backend — one batched query for the whole page.
    invoice_status: MemberInvoiceStatus = "none"


class MemberListOut(BaseModel):
    items: list[MemberListItem]
    total: int
    page: int
    page_size: int


class MemberLevelSummary(BaseModel):
    id: uuid.UUID
    name: str
    alias: str | None = None
    capacity: int | None
    member_count: int


class MemberProgramSummary(BaseModel):
    id: uuid.UUID
    name: str
    member_count: int


class MemberIssue(BaseModel):
    """One row of the "Perlu tindakan" list.

    `count` here is LEVELS for kind="over_capacity" (how many levels are
    over their capacity) — not members. The member list for that same kind,
    `GET /members?issue=over_capacity`, returns every MEMBER of those
    levels, so its `total` is normally larger (e.g. one level 3-over gives
    issues count=1 here, list total=3 there). All other kinds already count
    members in both places. `GET /members?issue=any` is the union of all
    four kinds (there is no matching summary row for "any").
    """

    kind: Literal["no_level", "no_program", "over_capacity", "cuti"]
    label: str
    count: int


class MemberSummaryOut(BaseModel):
    """KPI strip + chart per level + donut per program + "Perlu tindakan"."""

    active: int
    cuti: int
    nonaktif: int
    total: int
    new_this_month: int
    per_level: list[MemberLevelSummary]
    per_program: list[MemberProgramSummary]
    issues: list[MemberIssue]
    #: KPI number: distinct members matched by GET /members?issue=any —
    #: NOT the sum of issues[].count (over_capacity there counts levels,
    #: and a member can match more than one issue at once).
    needs_action_members: int


class MemberEventOut(BaseModel):
    """One row of the member's history (contract fix A): `from_value`/
    `to_value` are the raw ids/status kept for anyone who needs them;
    `from_label`/`to_label` are the human text the Anggota detail panel
    actually shows (level/program/coach name, or the Indonesian status
    word), resolved server-side so the FE never has to."""

    id: uuid.UUID
    kind: MemberEventKind
    from_value: str | None
    to_value: str | None
    from_label: str | None
    to_label: str | None
    reason: str | None
    by_user_name: str | None
    at: UTCDateTime


class FamilyAccountOut(BaseModel):
    user_id: uuid.UUID
    name: str
    relation: str | None
    phone: str
    is_owner: bool


class MemberDetailOut(BaseModel):
    id: uuid.UUID
    reg_no: str | None
    name: str
    birth_date: date
    age: int
    sex: str
    is_self: bool
    status: MemberStatus
    level: MemberLevelRef | None
    program: MemberProgramRef | None
    coach: MemberCoachRef | None
    coach_options: list[MemberCoachRef]
    parent_name: str | None
    phone: str | None
    family_accounts: list[FamilyAccountOut]
    since: UTCDateTime
    cuti_note: str | None
    nonaktif_reason: str | None
    history: list[MemberEventOut]
    #: Hadir% over the last 3 months (contract anggota-hadir.md); null when
    #: there is no countable (sent) session yet. Computed for nonaktif too —
    #: the frontend shows "—" for nonaktif/null, not this field.
    attendance_pct: int | None = None
    #: This month's iuran chip (kontrak kelola-iuran.md §API).
    invoice_status: MemberInvoiceStatus = "none"


class MemberMoveIn(BaseModel):
    """Omitted = untouched. level_id: null clears the level (and the coach
    with it). Changing the level needs a reason (design: "Alasan ubah level,
    wajib, tanpa uji level")."""

    level_id: uuid.UUID | None = Field(default=None)
    program_id: uuid.UUID | None = Field(default=None)
    coach_profile_id: uuid.UUID | None = Field(default=None)
    reason: str | None = Field(default=None, max_length=300)

    model_config = {"extra": "forbid"}


class MemberStatusIn(BaseModel):
    status: StatusChange
    reason: str | None = Field(default=None, max_length=300)


class BulkMoveIn(BaseModel):
    athlete_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)
    program_id: uuid.UUID


class BulkMoveSkip(BaseModel):
    athlete_id: uuid.UUID
    code: str
    message: str


class BulkMoveOut(BaseModel):
    moved: int
    skipped: list[BulkMoveSkip]
