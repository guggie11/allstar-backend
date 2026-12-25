"""Keuangan Tahap 1 — Tarif (kontrak tarif.md).

A *tariff version* is a full snapshot: one monthly price per open
(program, class level) pair, plus the "biaya lain" fees, all effective
from the same `effective_month` (always the 1st, WIB). Nothing here is
ever edited in place after creation — "changing the tariff" always means
scheduling a brand new version; the version row and its price rows are
immutable history from the moment they are created. `cancelled_at` is the
only mutation a version ever receives, and only while it is still
TERJADWAL (status is computed, never stored — see
app.api.v1.finance.service.version_status). "At most one scheduled
version at a time" (contract §Domain) is enforced by the service layer's
pg_advisory_xact_lock, not by a schema constraint here — effective_month >
today is not something a static index can express, since "today" moves.
"""
import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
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

#: finance_invoices.status (kontrak kelola-iuran.md §Data).
INVOICE_STATUSES = ("belum", "lunas", "dispensasi")


class FinanceTariffVersion(Base, TimestampMixin):
    """One scheduled/active/past tariff snapshot."""

    __tablename__ = "finance_tariff_versions"
    __table_args__ = (
        # Lookups are always "versions at or before this month, newest
        # first" (current-as-of) or "the one version after it" (scheduled).
        Index("ix_finance_tariff_versions_effective_month", "effective_month"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: Always the 1st of the month (service layer enforces this — the
    #: column itself is a plain Date so SQLite tests don't need a CHECK).
    effective_month: Mapped[date] = mapped_column(Date, nullable=False)

    # ── Biaya lain (design FEE_DEF) ─────────────────────────────────────────
    # Biaya pendaftaran, Uji level, and Sesi pengganti are locked "Gratis" in
    # the design (owner decision) and are display-only — nothing to store.
    # These four are the only editable amounts (contract §Domain); the first
    # three default to 0 (design placeholder "0"), the late fee defaults to
    # "tidak ada" (NULL is a real, intentional state here, not a hole).
    fee_privat_sesi: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    fee_fun_holiday: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    fee_street_rolling: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    fee_denda: Mapped[int | None] = mapped_column(Integer, nullable=True)

    notify_parents: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    #: Families notified when this version was scheduled (contract §Domain:
    #: "count returned and shown"); 0 if notify_parents was off or nothing
    #: changed price-wise for any active athlete's family.
    notified_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    #: Set only when a still-TERJADWAL version is cancelled (contract: "at
    #: most ONE scheduled version at a time"; only scheduled ones may be
    #: cancelled). Never set on a BERLAKU/SELESAI version.
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    prices: Mapped[list["FinanceTariffPrice"]] = relationship(
        back_populates="version", cascade="all, delete-orphan", lazy="selectin",
    )


class FinanceTariffPrice(Base):
    """One (program, class level) monthly price inside a tariff version."""

    __tablename__ = "finance_tariff_prices"

    version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("finance_tariff_versions.id", ondelete="CASCADE"), primary_key=True,
    )
    # RESTRICT: a program/level still priced in some version cannot vanish
    # out from under its own history.
    program_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_programs.id", ondelete="RESTRICT"), primary_key=True, index=True,
    )
    class_level_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="RESTRICT"), primary_key=True, index=True,
    )
    #: Integer rupiah, never a float (contract §Rules: "money as integers").
    amount: Mapped[int] = mapped_column(Integer, nullable=False)

    version: Mapped["FinanceTariffVersion"] = relationship(back_populates="prices")


class FinanceInvoice(Base, TimestampMixin):
    """One athlete's monthly iuran for one `period_month` (kontrak
    kelola-iuran.md §Data). `amount`/`program_id`/`class_level_id` are a
    snapshot taken at issue time (`price_for` as of that month) — a later
    tariff change or a member's level move must not retroactively alter an
    invoice already issued (contract: "cuti/nonaktif after an invoice was
    issued: that invoice is NOT changed automatically"). `status` is the
    one real mutable field, driven only through the service layer so every
    change is recorded (audit log + this row's own last_reminded_at/paid_at).
    "Terlambat" is never stored — it is `status == 'belum' and club_today()
    > due_date`, computed wherever it is shown.
    """

    __tablename__ = "finance_invoices"
    __table_args__ = (
        UniqueConstraint("athlete_id", "period_month", name="uq_finance_invoices_athlete_period"),
        Index("ix_finance_invoices_period_month", "period_month"),
        Index("ix_finance_invoices_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # RESTRICT: an athlete with billing history cannot be deleted out from under it.
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="RESTRICT"), nullable=False, index=True,
    )
    #: Always the 1st of the billed month.
    period_month: Mapped[date] = mapped_column(Date, nullable=False)
    # RESTRICT: same reasoning as finance_tariff_prices — a program/level
    # referenced by invoice history cannot vanish out from under it.
    program_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_programs.id", ondelete="RESTRICT"), nullable=False, index=True,
    )
    class_level_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="RESTRICT"), nullable=False, index=True,
    )
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="belum", server_default="belum", nullable=False)
    paid_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    paid_note: Mapped[str | None] = mapped_column(String(100), nullable=True)
    waived_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_reminded_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    # SET NULL: removing the admin who last touched the invoice must not erase the invoice.
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    athlete = relationship("Athlete", lazy="selectin")
    program = relationship("Program", lazy="selectin")
    class_level = relationship("ClassLevel", lazy="selectin")
