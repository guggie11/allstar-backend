"""Profil anak, Tahap 1 (desain v6, papan 3.8 / 3.8b): the parent's own view
of a child's profile — general info, school, health, gear, contacts,
injuries and consents, all scoped to the athlete the account owns.
"""
import uuid
from datetime import UTC, date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

DOMINANT_HANDS = ("right", "left", "both")
BLOOD_TYPES = ("A", "B", "AB", "O")
#: New registration_consents kinds this stage adds, alongside the existing "media".
FAMILY_CONSENT_KINDS = ("media", "internal", "external_race", "ai")
INJURY_SOURCES = ("parent", "coach")
INJURY_STATUSES = ("waiting", "recovering", "recovered")
#: Contacts a parent can hold per athlete (contract §Backend).
MAX_CONTACTS_PER_ATHLETE = 6


class AthleteProfile(Base):
    """1:1 extension of Athlete with the fields Tahap 1 lets a parent edit.

    One `<section>_updated_at`/`<section>_updated_by` pair per editable
    section, so each card's footer can say who changed it last and when,
    independently of the other three.
    """

    __tablename__ = "athlete_profiles"

    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), primary_key=True
    )

    # ── Informasi umum ──────────────────────────────────────────────────
    nickname: Mapped[str | None] = mapped_column(String(30), nullable=True)
    birth_place: Mapped[str | None] = mapped_column(String(60), nullable=True)
    address: Mapped[str | None] = mapped_column(String(200), nullable=True)
    dominant_hand: Mapped[str | None] = mapped_column(String(10), nullable=True)
    general_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    general_updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # ── Sekolah ──────────────────────────────────────────────────────────
    school_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    school_grade: Mapped[str | None] = mapped_column(String(30), nullable=True)
    school_pickup: Mapped[str | None] = mapped_column(String(60), nullable=True)
    school_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    school_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    school_updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # ── Kesehatan (alergi & kondisi medis tetap di athletes.*) ──────────
    blood_type: Mapped[str | None] = mapped_column(String(2), nullable=True)
    medication_carried: Mapped[str | None] = mapped_column(String(200), nullable=True)
    routine_medication: Mapped[str | None] = mapped_column(String(200), nullable=True)
    doctor: Mapped[str | None] = mapped_column(String(150), nullable=True)
    insurance: Mapped[str | None] = mapped_column(String(100), nullable=True)
    coach_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    health_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    health_updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # ── Perlengkapan ─────────────────────────────────────────────────────
    shoe: Mapped[str | None] = mapped_column(String(100), nullable=True)
    helmet: Mapped[str | None] = mapped_column(String(60), nullable=True)
    protector: Mapped[str | None] = mapped_column(String(100), nullable=True)
    jersey: Mapped[str | None] = mapped_column(String(30), nullable=True)
    gear_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    gear_updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    athlete = relationship("Athlete", lazy="selectin")


class AthleteContact(Base, TimestampMixin):
    """Emergency contact / pickup person (Keluarga & akses, Tahap 1)."""

    __tablename__ = "athlete_contacts"
    __table_args__ = (
        UniqueConstraint("athlete_id", "emergency_order", name="uq_athlete_contacts_emergency_order"),
        CheckConstraint("emergency_order IS NULL OR emergency_order IN (1, 2)", name="ck_athlete_contacts_order"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    relation: Mapped[str] = mapped_column(String(30), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    can_pickup: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    emergency_order: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)


class AthleteInjury(Base):
    """One reported injury (Riwayat cedera, Tahap 1): parent-reported, coach-reviewed."""

    __tablename__ = "athlete_injuries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    what: Mapped[str] = mapped_column(String(150), nullable=False)
    care: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(10), default="parent", server_default="parent", nullable=False)
    status: Mapped[str] = mapped_column(String(15), default="waiting", server_default="waiting", nullable=False)
    reported_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), default=lambda: datetime.now(UTC).replace(tzinfo=None), server_default="now()",
        nullable=False,
    )
