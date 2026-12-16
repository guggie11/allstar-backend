"""create curriculum categories

The rows themselves come from app.core.curriculum_seed at startup, and only
into an empty table, so a club that later deletes a subcategory does not
see it return on the next deploy.

Revision ID: c3d4e5f6a7b8
Revises: b2d3f4a5c6e7
Create Date: 2026-12-16
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3d4e5f6a7b8"
down_revision: str | None = "b2d3f4a5c6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "curriculum_categories",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "parent_id",
            sa.Uuid(),
            sa.ForeignKey("curriculum_categories.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("code", sa.String(120), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.String(300), nullable=True),
        sa.Column("color", sa.String(20), nullable=True),
        sa.Column("icon", sa.String(50), nullable=True),
        sa.Column("default_measurement", sa.String(20), nullable=False, server_default="rubric"),
        sa.Column("default_required", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_curriculum_categories_code", "curriculum_categories", ["code"], unique=True)
    op.create_index("ix_curriculum_categories_parent_id", "curriculum_categories", ["parent_id"])
    # One name per level, ignoring case. UNIQUE(parent_id, name) would let
    # top-level duplicates through: NULL never equals NULL.
    op.create_index(
        "uq_curriculum_category_top_name",
        "curriculum_categories",
        [sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("parent_id IS NULL"),
    )
    op.create_index(
        "uq_curriculum_category_sub_name",
        "curriculum_categories",
        ["parent_id", sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("parent_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_curriculum_category_sub_name", table_name="curriculum_categories")
    op.drop_index("uq_curriculum_category_top_name", table_name="curriculum_categories")
    op.drop_index("ix_curriculum_categories_parent_id", table_name="curriculum_categories")
    op.drop_index("ix_curriculum_categories_code", table_name="curriculum_categories")
    op.drop_table("curriculum_categories")
