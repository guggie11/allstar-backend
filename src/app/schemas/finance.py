"""Keuangan Tahap 1 — Tarif (kontrak tarif.md): request/response schemas."""
import uuid
from datetime import date

from pydantic import BaseModel, Field

from app.schemas.common import UTCDateTime

MAX_PRICE = 100_000_000


class PriceIn(BaseModel):
    program_id: uuid.UUID
    class_level_id: uuid.UUID
    amount: int = Field(ge=1, le=MAX_PRICE)


class FeesIn(BaseModel):
    """The four editable "biaya lain" amounts (contract §Domain). `denda`
    may be omitted/null — "optional = none" is a real choice, not a gap."""

    privat_sesi: int = Field(default=0, ge=0, le=MAX_PRICE)
    fun_holiday: int = Field(default=0, ge=0, le=MAX_PRICE)
    street_rolling: int = Field(default=0, ge=0, le=MAX_PRICE)
    denda: int | None = Field(default=None, ge=0, le=MAX_PRICE)


class TariffScheduleIn(BaseModel):
    effective_month: date
    prices: list[PriceIn]
    fees: FeesIn = Field(default_factory=FeesIn)
    notify_parents: bool = True


class FeesOut(BaseModel):
    privat_sesi: int
    fun_holiday: int
    street_rolling: int
    denda: int | None


class PairOut(BaseModel):
    """One cell of the price matrix (contract §API `pairs`)."""

    program_id: uuid.UUID
    program_name: str
    class_level_id: uuid.UUID
    class_level_name: str
    open: bool
    active_count: int
    current_price: int | None
    scheduled_price: int | None


class VersionOut(BaseModel):
    id: uuid.UUID
    effective_month: date
    status: str
    fees: FeesOut
    notify_parents: bool
    notified_count: int
    created_at: UTCDateTime
    cancelled_at: UTCDateTime | None
    can_cancel: bool


class EffectiveOptionOut(BaseModel):
    value: date


class KpiOut(BaseModel):
    active_athletes: int
    monthly_billing_now: int
    avg_per_athlete: int
    cheapest_price: int | None
    most_expensive_price: int | None


class TariffsOut(BaseModel):
    current: VersionOut | None
    scheduled: VersionOut | None
    history: list[VersionOut]
    pairs: list[PairOut]
    effective_options: list[date]
    kpis: KpiOut


class ScheduleResultOut(BaseModel):
    id: uuid.UUID
    effective_month: date
    status: str
    notified_count: int


class CancelResultOut(BaseModel):
    id: uuid.UUID
    status: str
