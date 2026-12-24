"""Training reference data (PRD v1.4, F-31 and F-13b).

Two kinds of level live here. A *tier* (Pemula, Menengah, Mahir) is what a
curriculum material is pitched at; a *class level* (Swift, Canopus 1, ...)
is the group an athlete trains in, and always sits under one tier. That
link is how the training planner knows which materials fit a class.

Names are unique per table ignoring case, enforced by a unique index on
lower(name) so two requests racing each other cannot both win.
Rows that something points at are switched off rather than deleted: the
foreign keys are RESTRICT, so the database refuses the delete.
"""
import uuid
from datetime import time
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Time,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.coach import CoachProfile

PROGRAM_KINDS = ("regular", "private", "seasonal", "event")


def _unique_name(table: str) -> Index:
    return Index(f"uq_{table}_name", func.lower(text("name")), unique=True)


class _Reference:
    """Columns every reference table shares."""

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(String(300), nullable=True)
    order_index: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )


class TrainingDiscipline(_Reference, Base, TimestampMixin):
    """World Skate disciplines: General Inline Skating, Classic Freestyle Slalom, ..."""

    __tablename__ = "training_disciplines"
    __table_args__ = (_unique_name("training_disciplines"),)

    color: Mapped[str | None] = mapped_column(String(20), nullable=True)


class TrainingTier(_Reference, Base, TimestampMixin):
    """Pemula, Menengah, Mahir: the level a material is pitched at."""

    __tablename__ = "training_tiers"
    __table_args__ = (_unique_name("training_tiers"),)

    color: Mapped[str | None] = mapped_column(String(20), nullable=True)


class Venue(_Reference, Base, TimestampMixin):
    __tablename__ = "training_venues"
    __table_args__ = (_unique_name("training_venues"),)

    address: Mapped[str | None] = mapped_column(String(300), nullable=True)


class ClassLevelDiscipline(Base):
    __tablename__ = "class_level_disciplines"

    class_level_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="CASCADE"), primary_key=True
    )
    # RESTRICT: a discipline a class still teaches cannot be deleted.
    discipline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("training_disciplines.id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )


class ClassLevel(_Reference, Base, TimestampMixin):
    """A class an athlete trains in (Swift, Canopus 1, ...).

    L1..L5 is not stored: it is the position in the tier-then-order list, so
    reordering cannot leave two classes both claiming "L2".
    """

    __tablename__ = "class_levels"
    __table_args__ = (_unique_name("class_levels"),)

    tier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("training_tiers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Short name shown instead of/alongside the full name (design v6), e.g. "Elite 4".
    alias: Mapped[str | None] = mapped_column(String(40), nullable=True)
    #: Sessions the class trains per month (design v6); null = not set.
    sessions_per_month: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # What an athlete needs to move up from this class (design v3, board 09).
    # The top class ignores them: there is nowhere to move up to.
    promo_attendance_pct: Mapped[int] = mapped_column(
        SmallInteger, default=80, server_default="80", nullable=False
    )
    promo_material_pct: Mapped[int] = mapped_column(
        SmallInteger, default=100, server_default="100", nullable=False
    )
    promo_min_months: Mapped[int] = mapped_column(
        SmallInteger, default=4, server_default="4", nullable=False
    )
    promo_exam: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )

    disciplines: Mapped[list["TrainingDiscipline"]] = relationship(
        secondary="class_level_disciplines", lazy="selectin", order_by="TrainingDiscipline.order_index"
    )
    #: Rows of class_level_coaches, in the order they were given (position).
    #: Written explicitly by the service layer (each row needs a position,
    #: which a plain `secondary=` relationship cannot assign) — read through
    #: the `coaches` property below. Replaces the old single head_coach_id:
    #: a level may now have more than one coach (contract decision 2).
    level_coaches: Mapped[list["ClassLevelCoach"]] = relationship(
        lazy="selectin", order_by="ClassLevelCoach.position", viewonly=True,
    )

    @property
    def coaches(self) -> list["CoachProfile"]:
        return [lc.coach_profile for lc in self.level_coaches]


class ClassLevelCoach(Base):
    """Which coaches a class level has (contract decision 2, replaces the
    single class_levels.head_coach_id with a list).

    `position` is 1 for the coach that used to be the sole head coach
    (preserved by the migration) and increases for coaches added after; it
    is only an order, not a distinct role — Tahap 1 does not rank coaches
    on a level beyond "who was given it first".
    """

    __tablename__ = "class_level_coaches"

    class_level_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="CASCADE"), primary_key=True
    )
    # CASCADE: a coach profile cannot be deleted while it leads a level (the
    # guard in training/coaches.py checks this first), so this only ever
    # fires once that guard has already allowed the deletion.
    coach_profile_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="CASCADE"), primary_key=True, index=True,
    )
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    coach_profile = relationship("CoachProfile", lazy="selectin")


class Program(_Reference, Base, TimestampMixin):
    """A package athletes sign up for: Reguler Weekend, Private, ..."""

    __tablename__ = "training_programs"
    __table_args__ = (_unique_name("training_programs"),)

    kind: Mapped[str] = mapped_column(
        String(20), default="regular", server_default="regular", nullable=False
    )
    #: Keuangan Tahap 1 — Tarif (kontrak tarif.md, owner fix 25 Des 2026): a
    #: program the monthly tariff matrix prices at all. "Latihan bersama
    #: semua level" is `kind='regular'` but is NOT billed separately — it is
    #: part of Weekday/Weekend — so this can't be derived from `kind` alone
    #: at read time; it is its own flag, defaulted from `kind` only once, at
    #: creation (service.create_program), and toggleable afterwards.
    billed_monthly: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )

    # Which classes may join. A slot without a class meets with all of them.
    levels: Mapped[list["ClassLevel"]] = relationship(
        secondary="training_program_levels", lazy="selectin", order_by="ClassLevel.order_index"
    )
    # Every slot ever created for this program, active or not — the safe
    # upsert/history code (kontrak kelola-pelatihan-v7.md §0) is the only
    # thing that should read this; it needs the inactive rows too (to
    # reactivate instead of duplicating one, and to answer "is this venue
    # still kept"). Owns the cascade: deleting the program deletes every
    # slot row regardless of is_active.
    all_slots: Mapped[list["ProgramSlot"]] = relationship(
        back_populates="program",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="(ProgramSlot.weekday, ProgramSlot.start_time)",
    )
    # Active slots only — what every OTHER feature (schedule text, trial
    # slot choices, Pelatihan studio plan sessions, first-session date) must
    # read, so a deactivated slot (kontrak §0: removed from the schedule
    # but kept for its session history) never looks like a live choice
    # again (independent review follow-up, 24 Des 2026). view-only: write
    # through `all_slots`/the safe upsert, never through this one.
    slots: Mapped[list["ProgramSlot"]] = relationship(
        viewonly=True,
        lazy="selectin",
        primaryjoin=(
            "and_(Program.id == ProgramSlot.program_id, ProgramSlot.is_active == True)"
        ),
        order_by="(ProgramSlot.weekday, ProgramSlot.start_time)",
    )
    # "Sesuai janji" (Privat, Fun Holiday, Street Rolling): no slots, but a
    # different blocking text than a program that simply has no days picked
    # yet (kontrak kelola-pelatihan-v7.md §1) — with zero active slots there
    # is nothing else left to tell the two apart by.
    schedule_by_appointment: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )

    @property
    def level_ids(self) -> list[uuid.UUID]:
        return [level.id for level in self.levels]


class ProgramLevel(Base):
    __tablename__ = "training_program_levels"

    program_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_programs.id", ondelete="CASCADE"), primary_key=True
    )
    # RESTRICT: a class a program still takes cannot be deleted.
    class_level_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("class_levels.id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )


class ProgramSlot(Base, TimestampMixin):
    """One weekly time a program meets. The planner turns these into the
    sessions of a month, so they are structured, not free text."""

    __tablename__ = "training_program_slots"
    __table_args__ = (
        # One active slot per (program, weekday, class level) — the pair
        # SQLAlchemy keys the §0 upsert on (kontrak kelola-pelatihan-v7.md
        # §B1, review REQUEST_CHANGES). Two active slots sharing a key
        # would otherwise both keep generating sessions every week with no
        # way to tell them apart. NULL (the combined "semua level" slot)
        # needs its own index: a plain UNIQUE treats every NULL as distinct,
        # so (program_id, weekday, NULL) duplicates would sail through.
        Index(
            "uq_program_slots_active_level", "program_id", "weekday", "class_level_id",
            unique=True,
            postgresql_where=text("is_active AND class_level_id IS NOT NULL"),
            sqlite_where=text("is_active AND class_level_id IS NOT NULL"),
        ),
        Index(
            "uq_program_slots_active_combined", "program_id", "weekday",
            unique=True,
            postgresql_where=text("is_active AND class_level_id IS NULL"),
            sqlite_where=text("is_active AND class_level_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    program_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("training_programs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # 0 = Senin ... 6 = Minggu (Python's date.weekday()).
    weekday: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    venue_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("training_venues.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # NULL = every class level in the program.
    class_level_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("class_levels.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # False = removed from the schedule but kept (not deleted) because it
    # already generated sessions — training_sessions.program_slot_id is
    # ondelete=RESTRICT, so a hard delete would be refused by the database
    # anyway (kontrak kelola-pelatihan-v7.md §0). An inactive slot generates
    # no new sessions (see ensure_week's query) but its history stays intact.
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )

    program: Mapped["Program"] = relationship(back_populates="all_slots")
    venue: Mapped["Venue | None"] = relationship(lazy="selectin")
