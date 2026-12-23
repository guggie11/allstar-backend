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
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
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
#: Keluarga & akses, Tahap 2 (desain v6): the only two relations an invitation can carry.
INVITATION_RELATIONS = ("Ayah", "Ibu")
INVITATION_STATUSES = ("pending", "accepted", "cancelled")

#: Profil anak Tahap 3 (Dokumen & Galeri foto): athlete_files.kind values.
#: "gallery" may repeat per athlete; every other kind is at most one row.
DOCUMENT_KINDS = ("birth_cert", "school_card", "health_letter", "pas_photo")
#: Riwayat lomba: "race" also repeats per athlete (up to 3 per race, service-enforced).
FILE_KINDS = ("gallery", *DOCUMENT_KINDS, "race")

#: Riwayat lomba (papan 3.6): the six fixed events (contract §Owner decisions 7).
#: Timed events report time_ms; the rest report free-text result_text.
TIMED_RACE_EVENTS = ("sprint_200", "m500", "m1000")
TEXT_RACE_EVENTS = ("classic_slalom", "speed_slalom", "battle_slide")
RACE_EVENTS = (*TIMED_RACE_EVENTS, *TEXT_RACE_EVENTS)
RACE_MEDALS = ("emas", "perak", "perunggu")
#: timed events: time_ms must stay under this (contract: "< 10 min").
MAX_RACE_TIME_MS = 10 * 60 * 1000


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


class FamilyInvitation(Base, TimestampMixin):
    """Undangan ayah/ibu kedua untuk ikut memantau anak (Keluarga & akses, Tahap 2).

    `owner_id` is always the family root (contract §Model data) — the account
    an invitation belongs to never changes once sent, even though both the
    owner and an already-linked parent may manage it.
    """

    __tablename__ = "family_invitations"
    __table_args__ = (
        # Only one invitation may be in flight per family at a time.
        Index(
            "uq_family_invitations_pending_owner", "owner_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # SET NULL: the admin/parent who sent it may later be removed without erasing the invitation.
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    email: Mapped[str] = mapped_column(String(150), nullable=False)
    relation: Mapped[str] = mapped_column(String(10), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(10), default="pending", server_default="pending", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    accepted_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class AthleteFile(Base):
    """One stored file: a gallery photo, or one of the four document slots
    (Profil anak Tahap 3 — Dokumen & Galeri foto).

    Private storage only (contract §Storage): this row never carries a URL,
    just enough to rebuild the on-disk path from `athlete_id` + `id` + `ext`
    (app/core/storage.py) and to answer "what is this, and is it still
    valid" without ever touching the file itself.
    """

    __tablename__ = "athlete_files"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('gallery','birth_cert','school_card','health_letter','pas_photo','race')",
            name="ck_athlete_files_kind",
        ),
        # One row per (athlete, kind) for every kind except gallery and race,
        # which may repeat — enforced here, not only in the app. The real
        # concurrency control for "two concurrent first uploads of the same
        # document key" is the athlete FOR UPDATE lock in
        # service._own_athlete_for_update (serializes the whole
        # check-then-write); this index is the backstop in case that lock is
        # ever bypassed, not the primary mechanism.
        Index(
            "uq_athlete_files_doc_kind", "athlete_id", "kind",
            unique=True,
            postgresql_where=text("kind NOT IN ('gallery', 'race')"),
            sqlite_where=text("kind NOT IN ('gallery', 'race')"),
        ),
        # At most one cover photo per athlete.
        Index(
            "uq_athlete_files_cover", "athlete_id",
            unique=True,
            postgresql_where=text("is_cover"),
            sqlite_where=text("is_cover"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Riwayat lomba: which race this attachment belongs to (kind='race' only).
    race_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athlete_races.id", ondelete="CASCADE"), nullable=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    content_type: Mapped[str] = mapped_column(String(50), nullable=False)
    ext: Mapped[str] = mapped_column(String(5), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    has_thumb: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    #: health_letter only; required there (service layer), NULL everywhere else.
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_cover: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), default=lambda: datetime.now(UTC).replace(tzinfo=None),
        server_default="now()", nullable=False,
    )


class AthleteRace(Base, TimestampMixin):
    """One race a child took part in (Riwayat lomba, papan 3.6).

    Owner decision 1: results reported by parents count immediately — no
    verification state. Owner decision 8: a report with the same race name
    (case/space-insensitive, via `name_key`) + same date for the same child
    is folded into the SAME race instead of creating a duplicate — the
    service's find-or-create goes through `name_key` + `race_date`, backed
    by the unique constraint below (not just an app-level check).
    """

    __tablename__ = "athlete_races"
    __table_args__ = (
        UniqueConstraint("athlete_id", "name_key", "race_date", name="uq_athlete_races_name_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    #: lower-cased, collapsed-whitespace `name` — the find-or-create / dedupe key.
    name_key: Mapped[str] = mapped_column(String(150), nullable=False)
    race_date: Mapped[date] = mapped_column(Date, nullable=False)
    location: Mapped[str | None] = mapped_column(String(150), nullable=True)
    #: Owner decision 4: hidden in the UI while empty; no write path yet.
    coach_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class AthleteRaceResult(Base, TimestampMixin):
    """One event's result within a race (Riwayat lomba, papan 3.6).

    `time_ms` (timed events) and `result_text` (free-text events) are
    mutually exclusive by `event` — the service enforces which one is
    required for a given event; the CHECK below just keeps the six event
    keys themselves honest at the database level.
    """

    __tablename__ = "athlete_race_results"
    __table_args__ = (
        UniqueConstraint("race_id", "event", name="uq_athlete_race_results_race_event"),
        CheckConstraint(
            "event IN ('sprint_200','m500','m1000','classic_slalom','speed_slalom','battle_slide')",
            name="ck_athlete_race_results_event",
        ),
        CheckConstraint("medal IS NULL OR medal IN ('emas','perak','perunggu')", name="ck_athlete_race_results_medal"),
        CheckConstraint("time_ms IS NULL OR time_ms > 0", name="ck_athlete_race_results_time_ms_positive"),
        CheckConstraint("rank IS NULL OR rank >= 1", name="ck_athlete_race_results_rank"),
        CheckConstraint(
            "field_size IS NULL OR rank IS NULL OR field_size >= rank", name="ck_athlete_race_results_field_size"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    race_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athlete_races.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event: Mapped[str] = mapped_column(String(30), nullable=False)
    #: timed events (sprint_200/m500/m1000): required, milliseconds, >0, < 10 min.
    time_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: non-timed events (classic_slalom/speed_slalom/battle_slide): required free text.
    result_text: Mapped[str | None] = mapped_column(String(50), nullable=True)
    rank: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    field_size: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    medal: Mapped[str | None] = mapped_column(String(10), nullable=True)


class AthleteMeasurement(Base, TimestampMixin):
    """One body-composition measurement (Komposisi tubuh, papan 3.5).

    Owner decision 1: both parents (via `family_root_id`) record these
    themselves; one row per (athlete, measured_on) date (contract §Owner
    decisions 5). Every numeric field is stored as an integer tenths value —
    never a float (contract §Pitfalls) — so repeated edits/deltas never
    drift: `height_mm` = cm×10 (numerically millimeters), `weight_hg` = kg×10
    (hg = hectogram = 0.1 kg), `fat_pct_x10` = %×10, `muscle_hg` /
    `skeletal_hg` = kg×10. `fat_kg` and `bmi` are derived in the service,
    never stored (contract §Owner decisions 2).

    The CHECKs mirror contract §Owner decisions 6 exactly (height 50–220 cm,
    weight 5–150 kg, fat 2–60 %, 0 < muscle < weight, 0 < skeletal < weight
    and skeletal ≤ muscle when muscle is given) — the service validates the
    same ranges first for a house AppException error code; these are the
    database-level backstop.
    """

    __tablename__ = "athlete_measurements"
    __table_args__ = (
        UniqueConstraint("athlete_id", "measured_on", name="uq_athlete_measurements_date"),
        CheckConstraint(
            "height_mm IS NULL OR (height_mm >= 500 AND height_mm <= 2200)",
            name="ck_athlete_measurements_height",
        ),
        CheckConstraint("weight_hg >= 50 AND weight_hg <= 1500", name="ck_athlete_measurements_weight"),
        CheckConstraint(
            "fat_pct_x10 IS NULL OR (fat_pct_x10 >= 20 AND fat_pct_x10 <= 600)",
            name="ck_athlete_measurements_fat",
        ),
        CheckConstraint(
            "muscle_hg IS NULL OR (muscle_hg > 0 AND muscle_hg < weight_hg)",
            name="ck_athlete_measurements_muscle",
        ),
        CheckConstraint(
            "skeletal_hg IS NULL OR (skeletal_hg > 0 AND skeletal_hg < weight_hg "
            "AND (muscle_hg IS NULL OR skeletal_hg <= muscle_hg))",
            name="ck_athlete_measurements_skeletal",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    measured_on: Mapped[date] = mapped_column(Date, nullable=False)
    height_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    weight_hg: Mapped[int] = mapped_column(Integer, nullable=False)
    fat_pct_x10: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    muscle_hg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    skeletal_hg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    measured_by: Mapped[str | None] = mapped_column(String(60), nullable=True)
    #: Owner decision 3: hidden in the UI while empty; no write path yet.
    coach_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
