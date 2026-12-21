"""Pegawai (staff), design v6 board 5.4: people with no account obligation.

A pegawai is not a coach: the club does not owe them an app login. An
existing account may be linked afterwards (`user_id`, optional, unique) but
this page never creates one — that stays the job of Users & akses.
"""
import uuid
from datetime import date

from sqlalchemy import Date, ForeignKey, SmallInteger, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

JOBS = ("admin_ops", "social_media", "cleaning", "other")
STATUSES = ("active", "leave", "inactive")


class StaffMember(Base, TimestampMixin):
    __tablename__ = "staff_members"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    job: Mapped[str] = mapped_column(String(20), nullable=False)
    duties: Mapped[str | None] = mapped_column(String(200), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    work_hours: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active", nullable=False
    )
    joined_year: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # SET NULL: removing the linked account must not delete the staff record.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        unique=True,
        nullable=True,
    )

    user = relationship("User", lazy="selectin")
    documents: Mapped[list["StaffDocument"]] = relationship(
        back_populates="staff",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="StaffDocument.valid_until",
    )


class StaffDocument(Base, TimestampMixin):
    __tablename__ = "staff_documents"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    staff_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("staff_members.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    #: NULL = does not expire.
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)

    staff: Mapped["StaffMember"] = relationship(back_populates="documents")
