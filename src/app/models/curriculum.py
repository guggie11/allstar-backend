"""Curriculum models (PRD F-13a).

A curriculum category is either a category (no parent) or a subcategory
(parent is a category). Two levels is a product rule from the PRD: pelatih
pick from a short list, not a tree. The service enforces it.
"""
import uuid

from sqlalchemy import (
    JSON,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

#: How a material in this subcategory is scored by default.
MEASUREMENTS = ("rubric", "rubric_time", "rubric_count", "numeric", "scale", "none")
#: How dangerous a material is to practise; decides the protective gear.
RISKS = ("low", "medium", "high")
MODALITIES = ("skates", "no_skates")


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


class MaterialDiscipline(Base):
    __tablename__ = "curriculum_material_disciplines"

    material_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("curriculum_materials.id", ondelete="CASCADE"), primary_key=True
    )
    # RESTRICT: a discipline a material still names cannot be deleted.
    discipline_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("training_disciplines.id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )


class MaterialPrerequisite(Base):
    """`prerequisite_id` must be mastered before `material_id` opens."""

    __tablename__ = "curriculum_material_prerequisites"

    material_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("curriculum_materials.id", ondelete="CASCADE"), primary_key=True
    )
    # RESTRICT: a material others build on cannot be deleted from under them.
    prerequisite_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("curriculum_materials.id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )


class CurriculumMaterial(Base, TimestampMixin):
    """One thing an athlete learns (design v3 board 07/08: the material card).

    Written by the Head Coach and used as soon as it is active; there is no
    approval step. Inactive = draft: kept, but not offered in sessions.
    """

    __tablename__ = "curriculum_materials"
    __table_args__ = (
        Index("uq_curriculum_materials_name", func.lower(text("name")), unique=True),
        UniqueConstraint("code", name="uq_curriculum_materials_code"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Always a subcategory (second level); the service refuses a top category.
    subcategory_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("curriculum_categories.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    # The curriculum tier (Pemula, Menengah, Mahir) the material is pitched at.
    tier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("training_tiers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # NULL = the subcategory's default.
    measurement: Mapped[str | None] = mapped_column(String(20), nullable=True)
    required: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    objective: Mapped[str | None] = mapped_column(Text, nullable=True)
    steps: Mapped[list] = mapped_column(
        JSON, default=list, server_default=text("'[]'"), nullable=False
    )
    #: [{"mistake": ..., "cue": ...}]
    mistakes: Mapped[list] = mapped_column(
        JSON, default=list, server_default=text("'[]'"), nullable=False
    )
    #: Four levels: Belum bisa, Dalam proses, Cukup baik, Mahir.
    rubric: Mapped[list] = mapped_column(
        JSON, default=list, server_default=text("'[]'"), nullable=False
    )
    risk: Mapped[str] = mapped_column(String(10), default="low", server_default="low", nullable=False)
    protective_gear: Mapped[str | None] = mapped_column(String(200), nullable=True)
    equipment: Mapped[str | None] = mapped_column(String(200), nullable=True)
    dose: Mapped[str | None] = mapped_column(String(100), nullable=True)
    video_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # From the club's curriculum workbook (Detail Materi sheet).
    #: Stable short code, e.g. WU-01; the key a workbook import matches on.
    code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: "skates" (dengan inline skate) or "no_skates" (tanpa inline skate).
    modality: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: Planning age group, e.g. "6–9" or "16+"; empty = every age.
    age_group: Mapped[str | None] = mapped_column(String(20), nullable=True)
    safety_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Reference codes, e.g. "S1; S3", pointing at CurriculumReference.code.
    sources: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: What to film when there is no video link yet.
    video_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: Readiness that is not another material ("mampu berhenti dengan andal").
    prerequisite_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: What a material leads to that is not another material ("Simulasi lomba").
    unlock_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    order_index: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )

    disciplines = relationship(
        "TrainingDiscipline",
        secondary="curriculum_material_disciplines",
        lazy="selectin",
        order_by="TrainingDiscipline.order_index",
    )
    prerequisites: Mapped[list["CurriculumMaterial"]] = relationship(
        secondary="curriculum_material_prerequisites",
        primaryjoin="CurriculumMaterial.id == MaterialPrerequisite.material_id",
        secondaryjoin="CurriculumMaterial.id == MaterialPrerequisite.prerequisite_id",
        lazy="selectin",
        join_depth=1,
    )

    @property
    def discipline_ids(self) -> list[uuid.UUID]:
        return [d.id for d in self.disciplines]

    @property
    def prerequisite_ids(self) -> list[uuid.UUID]:
        return [m.id for m in self.prerequisites]


class CurriculumReference(Base, TimestampMixin):
    """A source the curriculum was built from (workbook sheet Referensi)."""

    __tablename__ = "curriculum_references"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(10), unique=True, nullable=False)
    author: Mapped[str | None] = mapped_column(String(300), nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    year: Mapped[str | None] = mapped_column(String(20), nullable=True)
    used_for: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)
