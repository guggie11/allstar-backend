"""Coach profiles (design v3, board 10: Manajemen coach).

A coach is a user account plus this profile. The account carries the login
and the role (Pelatih or Head Coach); the profile carries what the club
shows and plans with: position, specialisation, disciplines, programs,
certificates and whether the coach appears on the public site.

Which class levels a coach leads is not stored here: it is
class_levels.head_coach_id, so a level always has at most one lead coach.
"""
import uuid
from datetime import date

from sqlalchemy import (
    Boolean,
    Date,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

#: Head Coach gets the head-coach role; Coach and Asisten get the coach role.
POSITIONS = ("head_coach", "coach", "assistant")
#: Leave and inactive coaches keep their history but get no schedule.
STATUSES = ("active", "leave", "inactive")


class CoachProfile(Base, TimestampMixin):
    __tablename__ = "coach_profiles"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # CASCADE: removing the account removes the profile, never the classes
    # (class_levels.head_coach_id is SET NULL).
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    position: Mapped[str] = mapped_column(
        String(20), default="coach", server_default="coach", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )
    specialization: Mapped[str | None] = mapped_column(String(200), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    #: Free text as the club writes it, e.g. "6 tahun melatih".
    experience: Mapped[str | None] = mapped_column(String(100), nullable=True)
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    joined_year: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    is_public: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    #: Position among the public coaches on the landing page.
    public_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    user = relationship("User", lazy="selectin")
    disciplines = relationship(
        "TrainingDiscipline",
        secondary="coach_profile_disciplines",
        lazy="selectin",
        order_by="TrainingDiscipline.order_index",
    )
    programs = relationship(
        "Program",
        secondary="coach_profile_programs",
        lazy="selectin",
        order_by="Program.order_index",
    )
    certifications: Mapped[list["CoachCertification"]] = relationship(
        back_populates="coach",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="CoachCertification.valid_until",
    )
    #: Levels an assistant stands in on, without taking the lead (class_levels.head_coach_id).
    assisted_levels = relationship(
        "ClassLevel",
        secondary="coach_assisted_levels",
        lazy="selectin",
    )


class CoachDiscipline(Base):
    __tablename__ = "coach_profile_disciplines"

    coach_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    discipline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("training_disciplines.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )


class CoachProgram(Base):
    __tablename__ = "coach_profile_programs"

    coach_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    program_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("training_programs.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )


class CoachCertification(Base, TimestampMixin):
    __tablename__ = "coach_certifications"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    coach_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("coach_profiles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    #: NULL = does not expire.
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)

    coach: Mapped["CoachProfile"] = relationship(back_populates="certifications")


class CoachAssistedLevel(Base):
    """Levels an assistant coach is noted as helping with (design v6).

    Does not take the level's lead: that stays class_levels.head_coach_id,
    one lead coach per level.
    """

    __tablename__ = "coach_assisted_levels"

    coach_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("coach_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    class_level_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("class_levels.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
