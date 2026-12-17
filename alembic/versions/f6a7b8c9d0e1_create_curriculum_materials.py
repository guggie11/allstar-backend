"""curriculum materials, their disciplines and prerequisites

Design v3 board 07/08, shown inside Kelola pelatihan. Also removes the
separate Kurikulum menu entry: the curriculum now lives on /training.

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-17
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f6a7b8c9d0e1"
down_revision: str | None = "e5f6a7b8c9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "curriculum_materials",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "subcategory_id",
            sa.Uuid(),
            sa.ForeignKey("curriculum_categories.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column(
            "tier_id",
            sa.Uuid(),
            sa.ForeignKey("training_tiers.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("measurement", sa.String(20), nullable=True),
        sa.Column("required", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("objective", sa.Text(), nullable=True),
        sa.Column("steps", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("mistakes", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("rubric", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("risk", sa.String(10), nullable=False, server_default="low"),
        sa.Column("protective_gear", sa.String(200), nullable=True),
        sa.Column("equipment", sa.String(200), nullable=True),
        sa.Column("dose", sa.String(100), nullable=True),
        sa.Column("video_url", sa.String(500), nullable=True),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "uq_curriculum_materials_name", "curriculum_materials", [sa.text("lower(name)")], unique=True
    )
    op.create_index(
        "ix_curriculum_materials_subcategory_id", "curriculum_materials", ["subcategory_id"]
    )
    op.create_index("ix_curriculum_materials_tier_id", "curriculum_materials", ["tier_id"])
    op.create_table(
        "curriculum_material_disciplines",
        sa.Column(
            "material_id",
            sa.Uuid(),
            sa.ForeignKey("curriculum_materials.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "discipline_id",
            sa.Uuid(),
            sa.ForeignKey("training_disciplines.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
    )
    op.create_index(
        "ix_curriculum_material_disciplines_discipline_id",
        "curriculum_material_disciplines",
        ["discipline_id"],
    )
    op.create_table(
        "curriculum_material_prerequisites",
        sa.Column(
            "material_id",
            sa.Uuid(),
            sa.ForeignKey("curriculum_materials.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "prerequisite_id",
            sa.Uuid(),
            sa.ForeignKey("curriculum_materials.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
    )
    op.create_index(
        "ix_curriculum_material_prerequisites_prerequisite_id",
        "curriculum_material_prerequisites",
        ["prerequisite_id"],
    )

    # The separate Kurikulum page is gone; drop its menu entry and role links.
    op.execute(
        "DELETE FROM menu_roles WHERE menu_id IN (SELECT id FROM menus WHERE path = '/curriculum')"
    )
    op.execute("DELETE FROM menus WHERE path = '/curriculum'")


def downgrade() -> None:
    op.drop_index(
        "ix_curriculum_material_prerequisites_prerequisite_id",
        table_name="curriculum_material_prerequisites",
    )
    op.drop_table("curriculum_material_prerequisites")
    op.drop_index(
        "ix_curriculum_material_disciplines_discipline_id",
        table_name="curriculum_material_disciplines",
    )
    op.drop_table("curriculum_material_disciplines")
    op.drop_index("ix_curriculum_materials_tier_id", table_name="curriculum_materials")
    op.drop_index("ix_curriculum_materials_subcategory_id", table_name="curriculum_materials")
    op.drop_index("uq_curriculum_materials_name", table_name="curriculum_materials")
    op.drop_table("curriculum_materials")
    # The menu entry is not restored: the page it pointed at no longer exists.
