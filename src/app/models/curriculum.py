"""Curriculum models (PRD F-13a).

A curriculum category is either a category (no parent) or a subcategory
(parent is a category). Two levels is a product rule from the PRD: pelatih
pick from a short list, not a tree. The service enforces it.
"""
import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

#: How a material in this subcategory is scored by default.
MEASUREMENTS = ("rubric", "rubric_time", "rubric_count", "numeric", "scale", "none")


class CurriculumCategory(Base, TimestampMixin):
    __tablename__ = "curriculum_categories"
    __table_args__ = (
        # One name per level, ignoring case. A plain UNIQUE(parent_id, name)
        # lets top-level duplicates through, because NULL never equals NULL,
        # so each level gets its own partial index.
        Index(
            "uq_curriculum_category_top_name",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("parent_id IS NULL"),
            sqlite_where=text("parent_id IS NULL"),
        ),
        Index(
            "uq_curriculum_category_sub_name",
            "parent_id",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("parent_id IS NOT NULL"),
            sqlite_where=text("parent_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # RESTRICT, not CASCADE: removing a category must never silently take
    # its subcategories (and later the materials filed under them) along.
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("curriculum_categories.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # Stable key for seeds and integrations; never changes once saved.
    code: Mapped[str] = mapped_column(String(120), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(String(300), nullable=True)
    color: Mapped[str | None] = mapped_column(String(20), nullable=True)
    icon: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # server_default mirrors the migration, so a later autogenerate does not
    # propose dropping these defaults.
    default_measurement: Mapped[str] = mapped_column(
        String(20), default="rubric", server_default="rubric", nullable=False
    )
    default_required: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    order_index: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
