"""Honor Tahap 1 (kontrak honor-tahap1.md): request/response schemas."""
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import UTCDateTime

MAX_RUPIAH = 100_000_000

Cycle = Literal["mingguan", "duamingguan", "bulanan"]
PersonType = Literal["coach", "staff"]
ContractKind = Literal["tetap", "paruh_waktu", "lepas"]


# ── Settings ─────────────────────────────────────────────────────────────


class PeriodOut(BaseModel):
    start: date
    end: date
    payday: date


class SettingsVersionOut(BaseModel):
    id: uuid.UUID
    cycle: Cycle
    cutoff: str
    payday: str
    effective_from: date
    created_at: UTCDateTime


class SettingsOut(BaseModel):
    current: SettingsVersionOut
    scheduled: SettingsVersionOut | None
    current_period: PeriodOut
    next_period_start: date


class SettingsIn(BaseModel):
    cycle: Cycle
    cutoff: str = Field(min_length=1, max_length=20)
    payday: str = Field(min_length=1, max_length=20)


# ── Components ───────────────────────────────────────────────────────────


class ComponentOut(BaseModel):
    code: str
    name: str
    type: Literal["TETAP", "SATUAN", "PERSEN", "BONUS", "POTONGAN"]
    unit: str | None
    source: str
    audience: Literal["coach", "both"]
    default_rate: int | None
    order_index: int
    used_count: int


class ComponentPatchIn(BaseModel):
    default_rate: int | None = Field(default=None, ge=0, le=MAX_RUPIAH)


# ── Contracts ────────────────────────────────────────────────────────────


class ContractComponentIn(BaseModel):
    code: str
    #: Required (non-null) for "gp"; optional override otherwise (null =
    #: use the catalog default_rate), validated by the service layer since
    #: the allowed range depends on the component's `type`.
    amount: int | None = None


class ContractIn(BaseModel):
    kind: ContractKind
    contract_until: date | None = None
    bank_name: str | None = Field(default=None, max_length=50)
    bank_account_number: str | None = Field(default=None, max_length=30)
    bank_account_holder: str | None = Field(default=None, max_length=100)
    note: str | None = None
    components: list[ContractComponentIn] = Field(default_factory=list)

    @field_validator("bank_account_number")
    @classmethod
    def _digits_only(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if not v.isdigit():
            raise ValueError("Nomor rekening hanya boleh berisi angka.")
        return v


class ContractComponentOut(BaseModel):
    code: str
    name: str
    type: str
    unit: str | None
    audience: Literal["coach", "both"]
    #: The amount actually applied: the contract's own override if set,
    #: else the catalog default_rate (may be null = "belum diatur").
    amount: int | None
    #: "khusus" when this contract overrides the catalog rate, "tarif
    #: bawaan" when it falls through to it (contract §API).
    source: Literal["khusus", "tarif bawaan"]


class ContractVersionOut(BaseModel):
    id: uuid.UUID
    kind: ContractKind
    contract_until: date | None
    #: Masked "····1234" unless the caller holds payroll.bank.read or is
    #: viewing their own contract (contract §Permissions).
    bank_name: str | None
    bank_account_number: str | None
    bank_account_holder: str | None
    note: str | None
    effective_from: date
    scheme: Literal["CAMPURAN", "GAJI TETAP", "PER SESI", "PER EVENT", "BELUM DIATUR"]
    components: list[ContractComponentOut]


class ContractOut(BaseModel):
    person_type: PersonType
    person_id: uuid.UUID
    name: str
    current: ContractVersionOut | None
    scheduled: ContractVersionOut | None
    #: First-ever contract takes effect at the current period's start;
    #: every later change takes effect at the next period's start —
    #: the FE note text needs to know which (contract §Frontend).
    next_period_start: date
    is_first: bool


class ContractSummaryOut(BaseModel):
    """One row of `GET /payroll/contracts?person_type=` (contract §API)."""

    person_id: uuid.UUID
    name: str
    scheme: Literal["CAMPURAN", "GAJI TETAP", "PER SESI", "PER EVENT", "BELUM DIATUR"]
    kind: ContractKind | None
    contract_until: date | None


# ── Honor Tahap 2: payroll periods (kontrak honor-tahap2.md) ──────────────

RunStatus = Literal["draf", "diajukan", "disetujui"]
ManualKind = Literal["lembur", "bonus", "kasbon", "potongan", "komponen"]


class SlipLineOut(BaseModel):
    type: str
    code: str | None
    name: str
    qty: int | None
    rate: int | None
    amount: int
    calc: str
    no_checkin: bool = False


class SessionRowOut(BaseModel):
    #: Honor Tahap 3: so the FE correction form can send the real session
    #: picked from this list (kontrak honor-tahap3.md §Corrections), instead
    #: of guessing an id from the label text.
    session_id: uuid.UUID
    date: date
    program: str
    duration_minutes: int
    no_checkin: bool


class PersonSummaryOut(BaseModel):
    person_type: PersonType
    id: uuid.UUID
    name: str
    role: str
    scheme: Literal["CAMPURAN", "GAJI TETAP", "PER SESI", "PER EVENT", "BELUM DIATUR"]
    component_summary: str
    total: int
    status: str
    no_checkin_count: int
    #: Honor Tahap 3 (kontrak honor-tahap3.md §Corrections): pending (menunggu)
    #: corrections from this person for this run — the admin people list's
    #: amber KOREKSI chip.
    pending_corrections: int = 0


class PeriodKpisOut(BaseModel):
    total: int
    honor_coach: int
    gaji_pegawai: int
    bonus: int
    potongan: int


class PeriodOut2(BaseModel):
    """`GET /payroll/periods/current` and `/{period_start}` (contract §API)."""

    period: PeriodOut
    status: RunStatus
    kpis: PeriodKpisOut
    people: list[PersonSummaryOut]
    can_submit: bool
    submit_reason: str | None
    returned_note: str | None


class ManualLineOut(BaseModel):
    id: uuid.UUID
    kind: ManualKind
    code: str | None
    qty: int | None
    base_amount: int | None
    amount: int
    note: str
    calc: str
    created_at: UTCDateTime


class PersonDetailOut(BaseModel):
    person_type: PersonType
    id: uuid.UUID
    name: str
    role: str
    scheme: Literal["CAMPURAN", "GAJI TETAP", "PER SESI", "PER EVENT", "BELUM DIATUR"]
    status: str
    lines: list[SlipLineOut]
    manual_lines: list[ManualLineOut]
    total: int
    no_checkin_count: int
    sessions: list[SessionRowOut]
    bank_name: str | None
    bank_account_number: str | None
    bank_account_holder: str | None
    locked: bool
    #: Honor Tahap 3 (kontrak honor-tahap3.md §Corrections): this person's
    #: corrections for this run, newest first.
    corrections: list["CorrectionOut"] = Field(default_factory=list)


class ManualLineIn(BaseModel):
    kind: ManualKind
    #: Required for kind='komponen' (pv/as/emas/perak/perunggu/pa/tr/ev).
    code: str | None = None
    #: Jam (lembur) or quantity (komponen).
    qty: int | None = Field(default=None, ge=1)
    #: pv only: the rupiah base the percent is applied to.
    base_amount: int | None = Field(default=None, ge=0, le=MAX_RUPIAH)
    note: str = Field(min_length=1, max_length=300)


class ReturnRunIn(BaseModel):
    note: str = Field(min_length=1, max_length=500)


class PeriodListRowOut(BaseModel):
    start: date
    end: date
    status: RunStatus
    total: int | None


# ── Honor Tahap 3: self honor (/payroll/me) + corrections (kontrak honor-tahap3.md) ──

CorrectionKind = Literal["tidak_tercatat", "durasi_salah", "menggantikan", "lainnya"]
CorrectionStatus = Literal["menunggu", "diterima", "ditolak"]


class CorrectionIn(BaseModel):
    """`POST /payroll/me/periods/{start}/corrections` body."""

    #: A session in the viewed period — the requester's own counted session,
    #: or (kind=menggantikan) any session of the period; staff must send
    #: null (service layer validates).
    session_id: uuid.UUID | None = None
    kind: CorrectionKind
    text: str = Field(min_length=1, max_length=1000)


class CorrectionLineIn(ManualLineIn):
    """Same shape/validation as a manual line (contract: \"reuse add_manual_line
    validation\") — used only inside `CorrectionAcceptIn.line`.
    """


class CorrectionAcceptIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)
    line: CorrectionLineIn | None = None


class CorrectionRejectIn(BaseModel):
    note: str = Field(min_length=1, max_length=500)


class CorrectionOut(BaseModel):
    id: uuid.UUID
    person_type: PersonType
    person_id: uuid.UUID
    person_name: str
    session_id: uuid.UUID | None
    #: "12 Des · Canopus 3" style label for the FE session picker/history —
    #: None when no session was picked ("Lainnya / tanpa sesi").
    session_label: str | None
    #: Honor Tahap 3: date + program of the correction's own session, split
    #: out so the admin KOREKSI block can render them separately from
    #: `session_label` (contract §Corrections); both None when no session.
    session_date: date | None = None
    session_program: str | None = None
    kind: CorrectionKind
    text: str
    status: CorrectionStatus
    admin_note: str | None
    manual_line_id: uuid.UUID | None
    created_at: UTCDateTime
    resolved_at: UTCDateTime | None


CorrectionOut.model_rebuild()
PersonDetailOut.model_rebuild()


class MePeriodRowOut(BaseModel):
    """One row of `GET /payroll/me`'s `periods` list."""

    start: date
    end: date
    payday: date
    status: RunStatus
    #: Live total while `draf` (so the current period shows its running
    #: number), the frozen slip total otherwise; None if the person has no
    #: slip/contract in that period at all.
    total: int | None


class MeKpisOut(BaseModel):
    """Current-period KPIs for `GET /payroll/me` (contract §Who/access)."""

    total: int
    #: Regular-hour (per-jam) + latihan bersama sessions in the current
    #: period — event sessions are not "sesi" in this KPI (contract text:
    #: "sesi {periode}").
    sessions: int
    pending_corrections: int


class MeOut(BaseModel):
    """`GET /payroll/me` (contract §Who/access)."""

    person_type: PersonType
    id: uuid.UUID
    name: str
    role: str
    periods: list[MePeriodRowOut]
    kpis: MeKpisOut


class MePeriodDetailOut(BaseModel):
    """`GET /payroll/me/periods/{start}` — same slip shape as the admin
    detail, plus this person's own corrections for that period.
    """

    person_type: PersonType
    id: uuid.UUID
    name: str
    role: str
    scheme: Literal["CAMPURAN", "GAJI TETAP", "PER SESI", "PER EVENT", "BELUM DIATUR"]
    status: str
    lines: list[SlipLineOut]
    manual_lines: list[ManualLineOut]
    total: int
    no_checkin_count: int
    sessions: list[SessionRowOut]
    bank_name: str | None
    bank_account_number: str | None
    bank_account_holder: str | None
    locked: bool
    corrections: list[CorrectionOut]

