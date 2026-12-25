"""Keuangan Tahap 1 — Tarif (kontrak tarif.md): request/response schemas."""
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import UTCDateTime

MAX_PRICE = 100_000_000

InvoiceStatus = Literal["belum", "lunas", "dispensasi"]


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


# ── Keuangan Tahap 2 — Kelola iuran (kontrak kelola-iuran.md) ───────────────


class InvoiceLevelRef(BaseModel):
    id: uuid.UUID
    name: str


class InvoiceProgramRef(BaseModel):
    id: uuid.UUID
    name: str


class InvoiceRowOut(BaseModel):
    """One row of the status table (contract §API `GET /invoices`)."""

    id: uuid.UUID
    athlete_id: uuid.UUID
    reg_no: str | None
    name: str
    initials: str
    level: InvoiceLevelRef | None
    program: InvoiceProgramRef | None
    amount: int
    status: InvoiceStatus
    #: computed: status == 'belum' and club_today() > due_date.
    overdue: bool
    note: str
    last_reminded_at: date | None
    #: Keuangan Tahap 3 (kontrak pembayaran.md): set while a parent/admin
    #: proof submission for this invoice is `menunggu`; the row's display
    #: status is "menunggu" even though `status` itself stays "belum".
    pending_submission_id: uuid.UUID | None = None


class ArrearsRowOut(BaseModel):
    """One \"Tunggakan\" row: an athlete with earlier months still `belum`
    (contract: \"sorted months desc then amount desc\")."""

    athlete_id: uuid.UUID
    name: str
    level: str | None
    months: list[str]
    amount: int


class MonthlyRateOut(BaseModel):
    month: date
    label: str
    lunas_pct: int
    belum_pct: int


class StatusCountsOut(BaseModel):
    all: int
    belum: int
    lunas: int
    dispensasi: int


class InvoiceSummaryOut(BaseModel):
    target: int
    collected: int
    pct: int
    paid_count: int
    unpaid_count: int
    unpaid_amount: int
    dispensasi_count: int
    total_count: int
    overdue: bool
    due_date: date
    arrears: list[ArrearsRowOut]
    monthly_rates: list[MonthlyRateOut]
    #: Keuangan Tahap 3: invoices currently locked by a `menunggu` submission.
    pending_count: int = 0


class InvoiceListOut(BaseModel):
    month: date
    rows: list[InvoiceRowOut]
    summary: InvoiceSummaryOut
    months_available: list[date]
    issuable_months: list[date]
    status_counts: StatusCountsOut


class InvoiceHistoryItemOut(BaseModel):
    id: uuid.UUID
    period_month: date
    label: str
    status: InvoiceStatus
    amount: int
    paid_at: date | None
    paid_note: str | None
    waived_reason: str | None


class OtherParentOut(BaseModel):
    """Second linked parent (kontrak kelola-iuran.md owner fix: design
    sends bills/pengingat/kuitansi to "ayah dan ibu"). Empty when the
    athlete is a self-registered adult or has only one parent account."""

    name: str
    phone: str | None


class InvoiceDetailOut(BaseModel):
    athlete_id: uuid.UUID
    name: str
    parent_name: str | None
    phone: str | None
    other_parents: list[OtherParentOut] = []
    amount: int
    period_month: date | None
    history: list[InvoiceHistoryItemOut]


class InvoicePatchIn(BaseModel):
    status: InvoiceStatus
    paid_at: date | None = None
    paid_note: str | None = Field(default=None, max_length=100)
    waived_reason: str | None = Field(default=None, max_length=300)

    model_config = {"extra": "forbid"}


class InvoiceOut(BaseModel):
    id: uuid.UUID
    athlete_id: uuid.UUID
    period_month: date
    amount: int
    status: InvoiceStatus
    paid_at: date | None
    paid_note: str | None
    waived_reason: str | None
    due_date: date
    last_reminded_at: date | None


class BulkInvoiceIn(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    action: Literal["lunas"]


class BulkInvoiceSkip(BaseModel):
    id: uuid.UUID
    code: str
    message: str


class BulkInvoiceOut(BaseModel):
    updated: int
    skipped: list[BulkInvoiceSkip]


class RemindInvoiceIn(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=500)


class RemindInvoiceOut(BaseModel):
    sent: int
    skipped: int


class IssueInvoicesIn(BaseModel):
    month: date


class IssueInvoicesOut(BaseModel):
    created: int
    existing: int
    skipped_no_price: int
    skipped_inactive: int


# ── Keuangan Tahap 3 — Pembayaran orang tua (kontrak pembayaran.md) ─────────

PaymentSubmissionStatus = Literal["menunggu", "diterima", "ditolak"]


class BankAccountOut(BaseModel):
    bank_name: str
    account_number: str
    account_holder: str


class BankAccountIn(BaseModel):
    bank_name: str = Field(min_length=1, max_length=60)
    account_number: str = Field(min_length=1, max_length=40)
    account_holder: str = Field(min_length=1, max_length=100)


class PaymentKidOut(BaseModel):
    """One child card in the parent payments page (contract §API)."""

    athlete_id: uuid.UUID
    name: str
    initials: str
    color: str
    class_text: str | None
    fee_month: int | None
    status: str  # lunas|menunggu|terlambat|belum|dispensasi|none


class PaymentSummaryOut(BaseModel):
    total_unpaid: int
    late_text: str
    pending_count: int
    pending_amount: int
    next_due: date | None


class ActiveBillOut(BaseModel):
    invoice_id: uuid.UUID
    athlete_id: uuid.UUID
    athlete_name: str
    athlete_initials: str
    color: str
    title: str  # "{Anak} · Iuran {Bulan} {Tahun}"
    program_level_text: str
    due_date: date
    amount: int
    status: str  # belum|menunggu|terlambat
    reject_reason: str | None


class PaymentHistoryItemOut(BaseModel):
    submission_id: uuid.UUID
    date: date
    title: str
    kids_text: str
    kid_ids: list[uuid.UUID] = []
    amount: int
    status: PaymentSubmissionStatus
    reject_reason: str | None
    receipt_available: bool


class RulePriceOut(BaseModel):
    program_name: str
    class_level_name: str
    amount: int


class PaymentRulesOut(BaseModel):
    due_day: int
    prices: list[RulePriceOut]
    no_late_fee: bool = True
    no_sibling_discount: bool = True


class ParentPaymentsPageOut(BaseModel):
    kids: list[PaymentKidOut]
    summary: PaymentSummaryOut
    active_bills: list[ActiveBillOut]
    history: list[PaymentHistoryItemOut]
    rules: PaymentRulesOut
    bank_account: BankAccountOut | None
    #: Design pre-fills the sender-name field with the logged-in user's own
    #: name (contract: still editable — the sender may not be the account
    #: holder, e.g. a grandparent transferring on the parent's behalf).
    sender_name_default: str


class SubmitPaymentOut(BaseModel):
    id: uuid.UUID
    status: PaymentSubmissionStatus
    reference: str
    total_amount: int


class PaymentQueueLineOut(BaseModel):
    invoice_id: uuid.UUID
    athlete_name: str
    period_month: date
    amount: int


class PaymentQueueItemOut(BaseModel):
    id: uuid.UUID
    family_root_user_id: uuid.UUID
    sender_name: str
    transfer_date: date
    total_amount: int
    reference: str
    status: PaymentSubmissionStatus
    created_at: UTCDateTime
    lines: list[PaymentQueueLineOut]


class PaymentQueueOut(BaseModel):
    rows: list[PaymentQueueItemOut]
    pending_count: int


class PaymentDetailOut(PaymentQueueItemOut):
    reject_reason: str | None
    reviewed_at: UTCDateTime | None
    receipt_no: str | None
    proof_content_type: str


class RejectPaymentIn(BaseModel):
    reason: str = Field(min_length=1, max_length=300)


class AttachProofIn(BaseModel):
    sender_name: str = Field(min_length=1, max_length=100)
    transfer_date: date


class DispensationRequestIn(BaseModel):
    athlete_id: uuid.UUID | None = None
    note: str | None = Field(default=None, max_length=500)
