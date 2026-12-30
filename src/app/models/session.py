"""Sesi latihan (4.4) + Dashboard coach (4.1), Tahap 1 (kontrak sesi-latihan.md).

A training session is generated from a ProgramSlot for one date (unique on
slot+date): the planner (Pelatihan studio) supplies its materials when a
published plan's session matches the same date, otherwise the session has
no materials and attendance/notes still work.

Coaches and the roster are snapshotted into training_session_coaches /
session_attendance the first time the session is opened (service layer),
so a later roster/coach-list change elsewhere does not move the ground
under an in-progress or already-sent session.
"""
import uuid
from datetime import date, datetime, time

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

SESSION_STATUSES = ("terjadwal", "berlangsung", "terkirim", "diliburkan")
#: Statuses a session can still be edited in without the 24h-after-send rule.
OPEN_STATUSES = ("terjadwal", "berlangsung")
ATTENDANCE_STATUSES = ("belum", "hadir", "telat", "izin", "alpa")
#: Attendance statuses that count as "present" for scoring (contract decision 8).
PRESENT_STATUSES = ("hadir", "telat")
#: session_events.kind — one row per 24h-window edit, plus these key actions.
SESSION_EVENT_KINDS = (
    "send", "diliburkan", "checkin", "undo_checkin", "izin", "score",
    "coach_masuk", "coach_pulang", "coach_undo", "note", "incident",
    #: Dashboard coach Tahap 2 (kontrak dashboard-coach.md §3): one row per
    #: "Kirim pengingat" call, reused (instead of a new table/migration) as
    #: the rate-limit marker — the latest `remind` event's `at` is the
    #: "pengingat sudah dikirim N menit lalu" clock.
    "remind",
)


class TrainingSession(Base, TimestampMixin):
    __tablename__ = "training_sessions"
    __table_args__ = (
        UniqueConstraint("program_slot_id", "date", name="uq_training_sessions_slot_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # RESTRICT: a slot a real session was generated from cannot vanish underneath it.
    program_slot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_program_slots.id", ondelete="RESTRICT"),
        nullable=False, index=True,
    )
    date: Mapped[date] = mapped_column(Date, nullable=False)
    # NULL = the slot's "semua level": the roster is every active member of
    # the program regardless of level (contract decision 1).
    class_level_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="RESTRICT"), nullable=True, index=True,
    )
    program_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_programs.id", ondelete="RESTRICT"), nullable=False, index=True,
    )
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    # SET NULL: a venue retired later must not take a past session down.
    venue_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_venues.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    # SET NULL: the Pelatihan studio plan session the materials came from, if
    # any (contract decision 1); losing the plan later must not remove the
    # session, it just stops resolving to fresh plan data.
    plan_session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_plan_sessions.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    status: Mapped[str] = mapped_column(
        String(20), default="terjadwal", server_default="terjadwal", nullable=False, index=True,
    )
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    incident: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    incident_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    # SET NULL: removing the coach who sent it must not erase the report.
    sent_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    # Set the first time the session is opened/started: the roster and
    # assigned coaches are snapshotted into session_attendance /
    # training_session_coaches at that moment (contract decision 2).
    roster_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    program_slot = relationship("ProgramSlot", lazy="selectin")
    class_level = relationship("ClassLevel", lazy="selectin")
    program = relationship("Program", lazy="selectin")
    venue = relationship("Venue", lazy="selectin")
    plan_session = relationship("PlanSession", lazy="selectin")
    coaches: Mapped[list["TrainingSessionCoach"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", lazy="selectin",
    )
    attendances: Mapped[list["SessionAttendance"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", lazy="selectin",
    )
    scores: Mapped[list["SessionScore"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", lazy="selectin",
    )


class TrainingSessionCoach(Base):
    """Coaches on duty for a session, snapshotted at open time; masuk/pulang
    (absen) is server time, per coach per session (contract decision 9)."""

    __tablename__ = "training_session_coaches"

    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_sessions.id", ondelete="CASCADE"), primary_key=True,
    )
    coach_profile_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="CASCADE"), primary_key=True, index=True,
    )
    masuk_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    pulang_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    session = relationship("TrainingSession", back_populates="coaches")
    coach_profile = relationship("CoachProfile", lazy="selectin")


class SessionAttendance(Base):
    """Roster snapshot: one row per athlete once the session is opened.

    `status='belum'` means not yet checked in; SEND turns every remaining
    `belum` into `alpa` (contract decision 7) — `administrasi` is not used
    in Tahap 1.
    """

    __tablename__ = "session_attendance"
    __table_args__ = (
        UniqueConstraint("session_id", "athlete_id", name="uq_session_attendance_session_athlete"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_sessions.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    status: Mapped[str] = mapped_column(String(10), default="belum", server_default="belum", nullable=False)
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    # SET NULL: removing the coach who recorded it must not erase the record.
    checked_in_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    izin_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Jadwal latihan (family side): planned-attendance RSVP. Information for
    #: the coach only — never marks attendance itself.
    rsvp_confirmed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    #: True only while the current `status == 'izin'` was set by a family
    #: member (not a coach) — the one flag that decides whether the family
    #: may cancel it again, and whether a coach's own izin may be overwritten
    #: (never) by a later family request.
    izin_by_family: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

    session = relationship("TrainingSession", back_populates="attendances")
    athlete = relationship("Athlete", lazy="selectin")


class SessionScore(Base):
    """One material's 1–5 score for one athlete in one session."""

    __tablename__ = "session_scores"
    __table_args__ = (
        UniqueConstraint(
            "session_id", "athlete_id", "material_id", name="uq_session_scores_session_athlete_material"
        ),
        CheckConstraint("score >= 1 AND score <= 5", name="ck_session_scores_range"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_sessions.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    athlete_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    # RESTRICT: a material scored somewhere is switched off, not deleted.
    material_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("curriculum_materials.id", ondelete="RESTRICT"), nullable=False, index=True,
    )
    score: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # SET NULL: removing the scoring coach must not erase the score.
    by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    session = relationship("TrainingSession", back_populates="scores")


class SessionEvent(Base):
    """History after sending + key actions (contract §Data): who, kind, field, from, to, at.

    Never edited or deleted — a plain Base model with no updated_at, like
    AthleteMemberEvent.
    """

    __tablename__ = "session_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_sessions.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    field: Mapped[str | None] = mapped_column(String(50), nullable=True)
    from_value: Mapped[str | None] = mapped_column(String(200), nullable=True)
    to_value: Mapped[str | None] = mapped_column(String(200), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)

    by_user = relationship("User", lazy="selectin")
