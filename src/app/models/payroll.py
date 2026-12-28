"""Honor Tahap 1 — Kontrak & honor per orang + Komponen honor + pengaturan
siklus (kontrak honor-tahap1.md).

Three tables, all versioned/catalog in the same spirit as finance.py's
tariff versions: nothing here is ever edited in place to change its
*effective* meaning — `payroll_settings` and `payroll_contracts` are both
append-only version rows keyed by `effective_from`, looked up "the latest
version at or before this date". `payroll_components` is the one mutable
catalog (its `default_rate` is a straight UPDATE, audited by the caller).

Tahap 1 scope only: no period payroll runs, no slips, no approval flow
(those are Tahap 2) — these tables exist to carry the settings/contract
*data* those stages will read.
"""
import uuid
from datetime import date

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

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
