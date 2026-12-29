"""Honor Tahap 1 — Kontrak & honor per orang + Komponen honor + pengaturan
siklus (kontrak honor-tahap1.md). Honor Tahap 2 (kontrak honor-tahap2.md)
adds the period payroll runs below.

Three tables, all versioned/catalog in the same spirit as finance.py's
tariff versions: nothing here is ever edited in place to change its
*effective* meaning — `payroll_settings` and `payroll_contracts` are both
append-only version rows keyed by `effective_from`, looked up "the latest
version at or before this date". `payroll_components` is the one mutable
catalog (its `default_rate` is a straight UPDATE, audited by the caller).

Tahap 2 adds `payroll_runs` (one per period, draf/diajukan/disetujui),
`payroll_manual_lines` (editable while draf — lembur/bonus/kasbon/potongan/
komponen) and the `payroll_slips`/`payroll_slip_lines` snapshot frozen at
submit time (contract §Flow & data).
"""
import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

#: payroll_runs.status (contract §Flow).
RUN_STATUSES = ("draf", "diajukan", "disetujui")
#: payroll_manual_lines.kind (contract Owner decision 3).
MANUAL_KINDS = ("lembur", "bonus", "kasbon", "potongan", "komponen")

CYCLES = ("mingguan", "duamingguan", "bulanan")
#: Valid cutoff per cycle (contract §Data): bulanan uses the tglNN/akhir set,
#: mingguan/duamingguan use a weekday. Cross-cycle mixing is rejected by the
#: service layer, not by a column constraint (SQLite has no shared CHECK
#: that could express "depends on another column" portably).
MONTHLY_CUTOFFS = ("tgl25", "tgl20", "akhir")
WEEKLY_CUTOFFS = ("jumat", "sabtu", "minggu")
MONTHLY_PAYDAYS = ("tgl31", "tgl28", "tgl1")
WEEKLY_PAYDAYS = ("senin", "selasa", "rabu")

CONTRACT_KINDS = ("tetap", "paruh_waktu", "lepas")

#: Component types (design TLOOK): TETAP (flat monthly), SATUAN (per unit:
#: sesi/hari/jam/atlet/hadir), PERSEN (percent of something, e.g. iuran),
#: BONUS (per medali), POTONGAN (deduction).
COMPONENT_TYPES = ("TETAP", "SATUAN", "PERSEN", "BONUS", "POTONGAN")
AUDIENCES = ("coach", "both")


class PayrollSettings(Base, TimestampMixin):
    """One pay-cycle configuration snapshot, versioned by `effective_from`
    (contract §Data: "a change applies from the next period"). The row with
    the latest `effective_from` <= the current period's start is BERLAKU;
    at most one row may have an `effective_from` after it (TERJADWAL) —
    enforced by the service layer (see payroll/service.py's `update_settings`),
    same pattern as finance.py's tariff versions.
    """

    __tablename__ = "payroll_settings"
    __table_args__ = (
        Index("ix_payroll_settings_effective_from", "effective_from"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cycle: Mapped[str] = mapped_column(String(20), nullable=False)
    cutoff: Mapped[str] = mapped_column(String(20), nullable=False)
    payday: Mapped[str] = mapped_column(String(20), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class PayrollComponent(Base, TimestampMixin):
    """The honor component catalogue (contract §Data, 15 seeded codes).

    `default_rate` NULL means "belum diatur" (design empty/amber state) —
    a real, intentional state, not a hole. `gp` (gaji pokok) and `ks`
    (kasbon) never carry a catalog rate at all (gp is always a per-person
    amount; ks is manual-only) — the service layer rejects a PATCH to
    either (see payroll/service.py's `_NO_CATALOG_RATE`).
    """

    __tablename__ = "payroll_components"

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    #: Display unit, e.g. "/sesi", "/hari", "/jam", "/atlet", "/medali",
    #: "/kali", "%"; NULL for TETAP (flat monthly, no per-unit suffix).
    unit: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: "SUMBER ANGKA" column in the design table: free text describing
    #: where the number comes from ("Tarif bawaan", "% dari iuran", "Manual").
    source: Mapped[str] = mapped_column(String(60), nullable=False)
    #: coach-only codes are rejected for a staff contract (contract §Data
    #: validation); `both` codes are offered to either.
    audience: Mapped[str] = mapped_column(String(10), nullable=False)
    default_rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class PayrollContract(Base, TimestampMixin):
    """One versioned contract snapshot for exactly one coach OR staff
    member (contract §Data). Bank fields are all nullable — a contract may
    be saved before banking details are known. Never edited in place after
    creation: a change always creates (or replaces, same `effective_from`)
    a new version row, same immutable-history pattern as
    finance.py's FinanceTariffVersion.
    """

    __tablename__ = "payroll_contracts"
    __table_args__ = (
        CheckConstraint(
            "(coach_profile_id IS NOT NULL) != (staff_member_id IS NOT NULL)",
            name="ck_payroll_contracts_one_person",
        ),
        Index("ix_payroll_contracts_coach_effective", "coach_profile_id", "effective_from"),
        Index("ix_payroll_contracts_staff_effective", "staff_member_id", "effective_from"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # RESTRICT: payroll/audit history must not vanish out from under a
    # coach/staff deletion (same reasoning as finance_tariff_prices).
    coach_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="RESTRICT"), nullable=True,
    )
    staff_member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("staff_members.id", ondelete="RESTRICT"), nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    contract_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    bank_name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    bank_account_number: Mapped[str | None] = mapped_column(String(30), nullable=True)
    bank_account_holder: Mapped[str | None] = mapped_column(String(100), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    components: Mapped[list["PayrollContractComponent"]] = relationship(
        back_populates="contract", cascade="all, delete-orphan", lazy="selectin",
    )


class PayrollContractComponent(Base):
    """One honor component attached to a contract version. `amount` NULL
    means "use the catalog default_rate" (contract §Data) — required
    (non-null) for `gp`, which has no catalog default at all.
    """

    __tablename__ = "payroll_contract_components"

    contract_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("payroll_contracts.id", ondelete="CASCADE"), primary_key=True,
    )
    # RESTRICT: a component referenced by contract history cannot be
    # removed from the catalogue out from under it (catalogue rows are
    # seeded, never deleted by this app anyway).
    code: Mapped[str] = mapped_column(
        String(10), ForeignKey("payroll_components.code", ondelete="RESTRICT"), primary_key=True,
    )
    amount: Mapped[int | None] = mapped_column(Integer, nullable=True)

    contract: Mapped["PayrollContract"] = relationship(back_populates="components")


# ═══════════════════════════════════════════════════════════════════════════
# Honor Tahap 2 — payroll periods (kontrak honor-tahap2.md §Flow & data)
# ═══════════════════════════════════════════════════════════════════════════


class PayrollRun(Base, TimestampMixin):
    """One payroll period (contract §Flow). `period_start` is the natural
    key — created lazily the first time the period is viewed/edited
    (service.get_period), with the cycle/cutoff/payday *snapshot* at that
    moment so a later settings change never reaches back into an already
    created run.
    """

    __tablename__ = "payroll_runs"
    __table_args__ = (
        UniqueConstraint("period_start", name="uq_payroll_runs_period_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    payday: Mapped[date] = mapped_column(Date, nullable=False)
    cycle: Mapped[str] = mapped_column(String(20), nullable=False)
    cutoff: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draf", server_default="draf", nullable=False)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    returned_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Totals snapshot, filled in at submit (contract: "freezes a
    #: snapshot"); while draf these stay NULL and the API computes them
    #: live from the current contracts/sessions instead.
    total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_coach: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_staff: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_bonus: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_potongan: Mapped[int | None] = mapped_column(Integer, nullable=True)

    manual_lines: Mapped[list["PayrollManualLine"]] = relationship(
        back_populates="run", cascade="all, delete-orphan", lazy="selectin",
    )
    slips: Mapped[list["PayrollSlip"]] = relationship(
        back_populates="run", cascade="all, delete-orphan", lazy="selectin",
    )


class PayrollManualLine(Base, TimestampMixin):
    """A manual slip line added while a run is `draf` (contract Owner
    decision 3): `lembur`/`bonus`/`kasbon`/`potongan`/`komponen`. Deletable
    while draf; frozen into `payroll_slip_lines` at submit and the run then
    moves out of `draf` so these become read-only (service layer checks
    `run.status`, not a DB flag — same as PayrollContract versions never
    being edited in place).
    """

    __tablename__ = "payroll_manual_lines"
    __table_args__ = (
        CheckConstraint(
            "(coach_profile_id IS NOT NULL) != (staff_member_id IS NOT NULL)",
            name="ck_payroll_manual_lines_one_person",
        ),
        Index("ix_payroll_manual_lines_run", "run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False,
    )
    coach_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="CASCADE"), nullable=True,
    )
    staff_member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("staff_members.id", ondelete="CASCADE"), nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: Component code for kind='komponen' (pv/as/emas/perak/perunggu/pa/tr/ev);
    #: NULL for lembur/bonus/kasbon/potongan.
    code: Mapped[str | None] = mapped_column(
        String(10), ForeignKey("payroll_components.code", ondelete="RESTRICT"), nullable=True,
    )
    #: Jam (lembur) or quantity (komponen); NULL for bonus/kasbon/potongan
    #: which are a straight rupiah amount.
    qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: pv's entered rupiah base (percent-of-base komponen only).
    base_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The resolved signed rupiah amount (negative for kasbon/potongan).
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    run: Mapped["PayrollRun"] = relationship(back_populates="manual_lines")


class PayrollSlip(Base, TimestampMixin):
    """One person's frozen slip for a run (contract: "freezes a snapshot"),
    created at submit time. Name/role/bank are a point-in-time snapshot —
    never joined live back to the coach/staff row — so a later profile edit
    cannot change an already-submitted slip.
    """

    __tablename__ = "payroll_slips"
    __table_args__ = (
        CheckConstraint(
            "(coach_profile_id IS NOT NULL) != (staff_member_id IS NOT NULL)",
            name="ck_payroll_slips_one_person",
        ),
        UniqueConstraint("run_id", "coach_profile_id", name="uq_payroll_slips_run_coach"),
        UniqueConstraint("run_id", "staff_member_id", name="uq_payroll_slips_run_staff"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False,
    )
    coach_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="RESTRICT"), nullable=True,
    )
    staff_member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("staff_members.id", ondelete="RESTRICT"), nullable=True,
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    role: Mapped[str] = mapped_column(String(100), nullable=False)
    scheme: Mapped[str] = mapped_column(String(20), nullable=False)
    bank_name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    #: Stored in full (never masked at rest); masked on read per permission
    #: (contract: "mask on read per permission"), same policy as
    #: PayrollContract.bank_account_number.
    bank_account_number: Mapped[str | None] = mapped_column(String(30), nullable=True)
    bank_account_holder: Mapped[str | None] = mapped_column(String(100), nullable=True)
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    no_checkin_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    run: Mapped["PayrollRun"] = relationship(back_populates="slips")
    lines: Mapped[list["PayrollSlipLine"]] = relationship(
        back_populates="slip", cascade="all, delete-orphan", lazy="selectin", order_by="PayrollSlipLine.order_index",
    )


class PayrollSlipLine(Base):
    """One frozen line of a slip — session-derived (gp/tj/jam/lb/ev/tr) or a
    frozen manual line (lembur/bonus/kasbon/potongan/<komponen code>).
    """

    __tablename__ = "payroll_slip_lines"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slip_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("payroll_slips.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    #: "gp", "tj", "jam" (per-hour sessions), "lb", "ev", "tr", "lembur",
    #: "bonus", "kasbon", "potongan", or a komponen code (pv/as/emas/...).
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    calc_text: Mapped[str] = mapped_column(Text, nullable=False)
    no_checkin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    slip: Mapped["PayrollSlip"] = relationship(back_populates="lines")


# ═══════════════════════════════════════════════════════════════════════════
# Honor Tahap 3 — koreksi slip (kontrak honor-tahap3.md §Corrections)
# ═══════════════════════════════════════════════════════════════════════════

#: payroll_corrections.kind.
CORRECTION_KINDS = ("tidak_tercatat", "durasi_salah", "menggantikan", "lainnya")
#: payroll_corrections.status.
CORRECTION_STATUSES = ("menunggu", "diterima", "ditolak")


class PayrollCorrection(Base, TimestampMixin):
    """A coach/staff member's request to fix their own DRAF slip (contract
    §Corrections): a session not recorded, a wrong duration, covering for
    another coach, or anything else free-text. Only actionable while the
    owning run is still `draf` — the service layer enforces that, not a
    DB flag, same as PayrollManualLine.
    """

    __tablename__ = "payroll_corrections"
    __table_args__ = (
        CheckConstraint(
            "(coach_profile_id IS NOT NULL) != (staff_member_id IS NOT NULL)",
            name="ck_payroll_corrections_one_person",
        ),
        Index("ix_payroll_corrections_run", "run_id"),
        Index("ix_payroll_corrections_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False,
    )
    coach_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="CASCADE"), nullable=True,
    )
    staff_member_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("staff_members.id", ondelete="CASCADE"), nullable=True,
    )
    #: The session the requester points at, if any. For kinds
    #: tidak_tercatat/durasi_salah/lainnya it must be one of the requester's
    #: own counted sessions in that period (TrainingSessionCoach row for the
    #: coach); only kind "menggantikan" ("Menggantikan coach lain") may point
    #: at any session of the period. Staff members have no sessions, so
    #: session_id must stay null for every kind (service layer enforces all
    #: of this, contract §Corrections). SET NULL: a session removed later
    #: must not erase the correction's own text/history.
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_sessions.id", ondelete="SET NULL"), nullable=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="menunggu", server_default="menunggu", nullable=False)
    admin_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    #: The manual line the admin added on accept, if any (contract: "accept
    #: ... optionally creates a manual line in the same transaction").
    manual_line_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("payroll_manual_lines.id", ondelete="SET NULL"), nullable=True,
    )
