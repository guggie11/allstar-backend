"""Self-service registration (design v4 board 09, docs/alur-pendaftaran.md).

A parent opens one account and registers any number of children; an adult
(18+) registers themself. Each child is an *athlete* owned by that account.
An athlete starts as a draft, gets a REG number when the account sends it,
and then moves through the club's steps:

    draft -> pending -> trial -> accepted -> active
                    \\-> declined

The level is never chosen here: a coach sets it after the trial session.
"""
import uuid
from datetime import date, datetime, time
from time import time_ns

from sqlalchemy import (
    JSON,
    BigInteger,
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
    Time,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

ACCOUNT_KINDS = ("parent", "self")
#: Keluarga & akses (Tahap 2, desain v6): "Wali" dihapus — hanya Ayah/Ibu.
RELATIONS = ("Ayah", "Ibu")
SEXES = ("L", "P")
EXPERIENCE = ("none", "self_taught", "club")
GEAR = ("complete", "skates_only", "advice")
STATUSES = ("draft", "pending", "trial", "active", "declined", "cuti", "nonaktif")
CONSENTS = ("rules", "risk", "data", "media")
#: Consents the account must give before anything is sent.
REQUIRED_CONSENTS = ("rules", "risk", "data")
#: Keys of Athlete.review_checks (Tahap A, admin registration review).
REVIEW_CHECK_KEYS = ("data", "setuju", "kontak", "sehat")
#: Reject reasons admitted by POST /{id}/reject (contract, pendaftaran-a-api.md).
#: Tahap B §API reuses the same list for POST /{id}/decision 'tolak'.reason.
REJECT_REASONS = (
    "Usia belum memenuhi",
    "Perlu surat izin dokter dulu",
    "Kelas penuh · masuk daftar tunggu",
    "Tidak hadir sesi coba 2 kali",
    "Lainnya",
)
#: Tahap B §Data model: athletes.decision.
DECISIONS = ("terima", "tolak")
#: Kelas + Anggota Tahap 1 (kontrak): member status changes an admin may make
#: directly (cuti/nonaktif/reactivate), as opposed to active, which is only
#: ever reached through a Tahap B decision.
MEMBER_STATUSES = ("active", "cuti", "nonaktif")
#: athlete_member_events.kind — one row per status change or level/program/
#: coach move, shown as the member's history (contract decision 3).
MEMBER_EVENT_KINDS = ("status", "level", "program", "coach")
#: Reasons required for these status changes (contract decision 3); free text.
REASON_REQUIRED_STATUSES = ("cuti", "nonaktif")


class TrialSession(Base, TimestampMixin):
    """One real occurrence of a trial session: a program slot on one date,
    or (pendaftaran-slot-khusus.md) an admin-made slot khusus with its own
    date, time and venue, not tied to any program's weekly schedule.

    Several athletes can share a session (up to `capacity`); the booked count
    is derived from athletes pointing at it, never stored twice.
    """

    __tablename__ = "trial_sessions"
    __table_args__ = (
        UniqueConstraint("program_slot_id", "date", name="uq_trial_sessions_slot_date"),
        CheckConstraint("capacity >= 1 AND capacity <= 30", name="ck_trial_sessions_capacity_range"),
        CheckConstraint(
            "(program_slot_id IS NOT NULL) OR "
            "(start_time IS NOT NULL AND end_time IS NOT NULL AND venue_id IS NOT NULL "
            "AND end_time > start_time)",
            name="ck_trial_sessions_custom_fields",
        ),
        # Two admins racing to create "the same" slot khusus must not both win;
        # the app-level duplicate check alone has a race window, so the database
        # itself refuses a second row (program_slot IS NULL scopes this away
        # from ordinary slot program rows, kept unique by the constraint above).
        Index(
            "uq_trial_sessions_custom_slot", "date", "start_time", "end_time", "venue_id",
            unique=True,
            postgresql_where=text("program_slot_id IS NULL"),
            sqlite_where=text("program_slot_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # RESTRICT: a slot a real trial session was booked against cannot vanish underneath it.
    # NULL = slot khusus: the hours and venue below are its own, not a program's.
    program_slot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_program_slots.id", ondelete="RESTRICT"),
        nullable=True, index=True,
    )
    date: Mapped[date] = mapped_column(Date, nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, default=6, server_default="6", nullable=False)

    # Slot khusus only (pendaftaran-slot-khusus.md paragraf Model jam/tempat satu sesi).
    start_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    end_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    # RESTRICT: a venue a slot khusus was booked against cannot vanish underneath it.
    venue_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_venues.id", ondelete="RESTRICT"), nullable=True, index=True,
    )
    # SET NULL: removing the admin who made the slot must not erase the slot itself.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    program_slot = relationship("ProgramSlot", lazy="selectin")


class RegistrantProfile(Base, TimestampMixin):
    """What a self-registered account adds to a user: who they are to the club."""

    __tablename__ = "registrant_profiles"
    __table_args__ = (
        # A family's second linked parent points here at most once (Keluarga &
        # akses, Tahap 2 §Model data): the owner account's own row is NULL.
        Index(
            "uq_registrant_profiles_family_owner", "family_owner_id",
            unique=True,
            postgresql_where=text("family_owner_id IS NOT NULL"),
            sqlite_where=text("family_owner_id IS NOT NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    # Ayah / Ibu for a parent account; empty for an adult athlete.
    relation: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # NULL for the family's owner account; the second linked parent points at
    # the owner (Keluarga & akses, Tahap 2 §Model data). SET NULL: an admin
    # revoking access, or the owner account being removed, must not delete
    # the linked account itself.
    family_owner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class Athlete(Base, TimestampMixin):
    """A person who will train: a child of the account, or the adult account holder."""

    __tablename__ = "athletes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # CASCADE: removing an account removes the children's data with it (UU PDP).
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    is_self: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    birth_date: Mapped[date] = mapped_column(Date, nullable=False)
    sex: Mapped[str] = mapped_column(String(1), nullable=False)
    experience: Mapped[str] = mapped_column(String(20), nullable=False)
    previous_club: Mapped[str | None] = mapped_column(String(100), nullable=True)
    gear: Mapped[str] = mapped_column(String(20), nullable=False)

    # Health: seen by coaches and admins only.
    health_condition: Mapped[str | None] = mapped_column(Text, nullable=True)
    allergy: Mapped[str | None] = mapped_column(Text, nullable=True)
    injury: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Emergency contact. For a child it defaults to the account holder.
    emergency_same_as_account: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    emergency_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    emergency_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # RESTRICT: a program someone signed up for cannot be deleted, only switched off.
    program_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_programs.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft", nullable=False, index=True)
    reg_no: Mapped[str | None] = mapped_column(String(20), unique=True, nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    media_consent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

    # ── Admin registration review (Tahap A, pendaftaran-a-api.md) ──────────
    # Keys: data, setuju, kontak, sehat (all bool). {} until an admin opens the file.
    review_checks: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}", nullable=False)
    # SET NULL: a trial session can be deleted (it never is here) without losing the athlete.
    trial_session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trial_sessions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    trial_coach_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="SET NULL"), nullable=True, index=True
    )
    trial_contacted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    #: None = attendance not recorded yet.
    trial_attended: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    trial_absences: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0", nullable=False)
    trial_scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    decision_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    # SET NULL: removing the admin who decided must not erase the decision itself.
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # ── Tahap B: asesmen, penempatan & keputusan, laporan ──────────────────
    former_member: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    # SET NULL: a class level can be retired without losing the athlete's history.
    former_level_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    # RESTRICT: a level an athlete is currently placed in cannot vanish underneath them.
    level_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="RESTRICT"), nullable=True, index=True,
    )
    # SET NULL: removing the coach profile must not erase the athlete; the
    # member page just shows no coach until one is chosen again. Cleared
    # whenever the level changes (Anggota, contract §Detail panel) since a
    # coach only makes sense for the level they are validated against.
    coach_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    decision: Mapped[str | None] = mapped_column(String(10), nullable=True)
    decision_level_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    first_session_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    first_slot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_program_slots.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    report_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    report_called: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

    program = relationship("Program", lazy="selectin")
    consents: Mapped[list["RegistrationConsent"]] = relationship(
        back_populates="athlete", cascade="all, delete-orphan", lazy="selectin"
    )
    trial_session: Mapped["TrialSession | None"] = relationship(lazy="selectin")
    trial_coach = relationship("CoachProfile", lazy="selectin", foreign_keys=[trial_coach_id])
    decided_by_user = relationship("User", lazy="selectin", foreign_keys=[decided_by])
    former_level = relationship("ClassLevel", lazy="selectin", foreign_keys=[former_level_id])
    level = relationship("ClassLevel", lazy="selectin", foreign_keys=[level_id])
    coach_profile = relationship("CoachProfile", lazy="selectin", foreign_keys=[coach_profile_id])
    decision_level = relationship("ClassLevel", lazy="selectin", foreign_keys=[decision_level_id])
    first_slot = relationship("ProgramSlot", lazy="selectin", foreign_keys=[first_slot_id])
    assessment: Mapped["RegistrationAssessment | None"] = relationship(
        back_populates="athlete", cascade="all, delete-orphan", lazy="selectin", uselist=False,
    )


class RegistrationConsent(Base):
    """One consent, as given when the registration was sent.

    Kept per athlete and per kind, with the terms version and who gave it, so
    the club can show later what was agreed to and when.
    """

    __tablename__ = "registration_consents"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    granted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    terms_version: Mapped[str] = mapped_column(String(20), nullable=False)
    given_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    given_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    #: Tie-break for "latest wins" (Profil anak T1 §Izin) when two rows share
    #: a `given_at` (same microsecond, e.g. the four consents one `submit()`
    #: writes together, or two requests landing in the same tick). `id` is a
    #: random UUID and carries no order; `given_at` alone is not guaranteed
    #: unique. Wall-clock nanoseconds are ~1000x finer than `given_at` and are
    #: assigned by Python per row at insert time (not batched), so two rows
    #: from the same call still get strictly increasing values reflecting the
    #: order they were actually created in.
    seq: Mapped[int] = mapped_column(BigInteger, default=time_ns, nullable=False)

    athlete: Mapped[Athlete] = relationship(back_populates="consents")


class RegistrationAssessment(Base, TimestampMixin):
    """Coach's asesmen for one athlete's sesi coba (Tahap B §Data model).

    One per athlete (unique athlete_id): editable until a decision is saved
    (D6), then frozen. coach_id/coach_name snapshot the trial coach at the
    time of saving, since trial_coach_id on Athlete can later change.
    """

    __tablename__ = "registration_assessments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, unique=True, index=True,
    )
    coach_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="SET NULL"), nullable=True,
    )
    coach_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    gear_safe: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    assessed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    assessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    athlete: Mapped[Athlete] = relationship(back_populates="assessment", foreign_keys=[athlete_id])
    scores: Mapped[list["RegistrationAssessmentScore"]] = relationship(
        back_populates="assessment", cascade="all, delete-orphan", lazy="selectin",
        order_by="RegistrationAssessmentScore.position",
    )


class RegistrationAssessmentScore(Base):
    """One scored material (1..5), snapshotted so a later curriculum edit
    does not change what a published report already showed (contract)."""

    __tablename__ = "registration_assessment_scores"
    __table_args__ = (
        UniqueConstraint("assessment_id", "material_id", name="uq_registration_assessment_scores_material"),
        CheckConstraint("score >= 1 AND score <= 5", name="ck_registration_assessment_scores_range"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    assessment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("registration_assessments.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    # SET NULL: a material later deactivated/removed from the curriculum must
    # not erase an already-saved score; material_name/tier_name/tier_order
    # below are the snapshot that keeps the report readable regardless.
    material_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("curriculum_materials.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    material_name: Mapped[str] = mapped_column(String(150), nullable=False)
    tier_name: Mapped[str] = mapped_column(String(100), nullable=False)
    tier_order: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    score: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)

    assessment: Mapped[RegistrationAssessment] = relationship(back_populates="scores")


class AthleteMemberEvent(Base):
    """One row of a member's history (Anggota, contract decision 3).

    Written for every status change (active<->cuti<->nonaktif) and every
    level/program/coach move; never edited or deleted, so it is a plain
    Base model with no updated_at. `reason` is required for cuti/nonaktif
    (MEMBER_EVENT_KINDS, REASON_REQUIRED_STATUSES) and free for the rest;
    the audit log for these endpoints stores only its length, never its
    text (contract §Anggota, "audit without free text").
    """

    __tablename__ = "athlete_member_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # CASCADE: an athlete's own history is part of the athlete's data (UU PDP).
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    from_value: Mapped[str | None] = mapped_column(String(100), nullable=True)
    to_value: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # SET NULL: removing the admin who made the change must not erase the event itself.
    by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)

    by_user = relationship("User", lazy="selectin")
