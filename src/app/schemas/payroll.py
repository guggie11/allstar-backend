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
