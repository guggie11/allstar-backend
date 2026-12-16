"""create training reference data (PRD v1.4, F-31)

Tables only; the starting rows come from app.core.training_seed at startup,
into empty tables. Also drops the "Kategori" menu entry under Kurikulum:
categories are now managed under Master data, and coaches read them at
/curriculum.

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-17
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e5f6a7b8c9"
down_revision: str | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _reference(name: str, *extra: sa.Column) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.String(300), nullable=True),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        *extra,
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(f"uq_{name}_name", name, [sa.text("lower(name)")], unique=True)


def upgrade() -> None:
    _reference("training_disciplines", sa.Column("color", sa.String(20), nullable=True))
    _reference("training_tiers", sa.Column("color", sa.String(20), nullable=True))
    _reference("training_venues", sa.Column("address", sa.String(300), nullable=True))
    _reference(
        "class_levels",
        sa.Column(
            "tier_id",
            sa.Uuid(),
            sa.ForeignKey("training_tiers.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("capacity", sa.Integer(), nullable=True),
        sa.Column(
            "head_coach_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_class_levels_tier_id", "class_levels", ["tier_id"])
    op.create_table(
        "class_level_disciplines",
        sa.Column(
            "class_level_id",
            sa.Uuid(),
            sa.ForeignKey("class_levels.id", ondelete="CASCADE"),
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
        "ix_class_level_disciplines_discipline_id", "class_level_disciplines", ["discipline_id"]
    )
    _reference(
        "training_programs",
        sa.Column("kind", sa.String(20), nullable=False, server_default="regular"),
    )
    op.create_table(
        "training_program_slots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("training_programs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("weekday", sa.SmallInteger(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column(
            "venue_id",
            sa.Uuid(),
            sa.ForeignKey("training_venues.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "class_level_id",
            sa.Uuid(),
            sa.ForeignKey("class_levels.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    for col in ("program_id", "venue_id", "class_level_id"):
        op.create_index(f"ix_training_program_slots_{col}", "training_program_slots", [col])

    # The Kategori child under Kurikulum is gone; delete it with its role links.
    op.execute(
        "DELETE FROM menu_roles WHERE menu_id IN "
        "(SELECT id FROM menus WHERE path = '/curriculum/categories')"
    )
    op.execute("DELETE FROM menus WHERE path = '/curriculum/categories'")


def downgrade() -> None:
    for col in ("class_level_id", "venue_id", "program_id"):
        op.drop_index(f"ix_training_program_slots_{col}", table_name="training_program_slots")
    op.drop_table("training_program_slots")
    op.drop_index("uq_training_programs_name", table_name="training_programs")
    op.drop_table("training_programs")
    op.drop_index("ix_class_level_disciplines_discipline_id", table_name="class_level_disciplines")
    op.drop_table("class_level_disciplines")
    op.drop_index("ix_class_levels_tier_id", table_name="class_levels")
    op.drop_index("uq_class_levels_name", table_name="class_levels")
    op.drop_table("class_levels")
    for name in ("training_venues", "training_tiers", "training_disciplines"):
        op.drop_index(f"uq_{name}_name", table_name=name)
        op.drop_table(name)
    # The menu entry is not restored: the next boot's seed recreates nothing
    # under /curriculum, and the page it pointed at now redirects.
