"""Training plans (Pelatihan studio, PRD F-33, design v3 board 12).

A plan is one class level's month in one program: its sessions come from
the program's weekly slots that meet that level, and each session lists the
curriculum materials in order with minutes, and the coaches on duty.

One plan per (class level, program, month). Draft until published; editing
a published plan makes it a draft again, so nothing changes under the
coaches' feet without being published again.
"""
import uuid
from datetime import date, datetime, time

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Time,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

PLAN_STATUSES = ("draft", "published")


class TrainingPlan(Base, TimestampMixin):
    __tablename__ = "training_plans"
    __table_args__ = (
        UniqueConstraint("class_level_id", "program_id", "month", name="uq_training_plans_level_program_month"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # RESTRICT: a class or program with plans is switched off, not deleted.
    class_level_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("class_levels.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    program_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_programs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    #: First day of the month planned.
    month: Mapped[date] = mapped_column(Date, nullable=False)
    #: Narrows the curriculum library; NULL = every discipline of the class.
    discipline_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_disciplines.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft", nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    sessions: Mapped[list["PlanSession"]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="(PlanSession.date, PlanSession.start_time)",
    )


class PlanSession(Base):
    __tablename__ = "training_plan_sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_plans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    date: Mapped[date] = mapped_column(Date, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    venue_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_venues.id", ondelete="SET NULL"), nullable=True
    )

    plan: Mapped["TrainingPlan"] = relationship(back_populates="sessions")
    items: Mapped[list["PlanItem"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PlanItem.position",
    )
    coaches = relationship("User", secondary="training_plan_session_coaches", lazy="selectin")

    @property
    def coach_ids(self) -> list[uuid.UUID]:
        return [u.id for u in self.coaches]


class PlanSessionCoach(Base):
    __tablename__ = "training_plan_session_coaches"

    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_plan_sessions.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class PlanItem(Base):
    __tablename__ = "training_plan_items"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("training_plan_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # RESTRICT: a material planned somewhere is switched off, not deleted.
    material_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("curriculum_materials.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    session: Mapped["PlanSession"] = relationship(back_populates="items")
