"""training plans (Pelatihan studio, F-33)

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-12-18
"""
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d0e1f2a3b4c5"
down_revision: str | None = "c9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "training_plans",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("class_level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="RESTRICT"),
                  nullable=False, index=True),
        sa.Column("program_id", sa.Uuid(), sa.ForeignKey("training_programs.id", ondelete="RESTRICT"),
                  nullable=False, index=True),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("discipline_id", sa.Uuid(), sa.ForeignKey("training_disciplines.id", ondelete="SET NULL")),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("published_at", sa.DateTime()),
        sa.Column("updated_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("class_level_id", "program_id", "month", name="uq_training_plans_level_program_month"),
    )
    op.create_table(
        "training_plan_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("plan_id", sa.Uuid(), sa.ForeignKey("training_plans.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column("venue_id", sa.Uuid(), sa.ForeignKey("training_venues.id", ondelete="SET NULL")),
    )
    op.create_table(
        "training_plan_session_coaches",
        sa.Column("session_id", sa.Uuid(), sa.ForeignKey("training_plan_sessions.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
                  index=True),
    )
    op.create_table(
        "training_plan_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("session_id", sa.Uuid(), sa.ForeignKey("training_plan_sessions.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("material_id", sa.Uuid(), sa.ForeignKey("curriculum_materials.id", ondelete="RESTRICT"),
                  nullable=False, index=True),
        sa.Column("minutes", sa.SmallInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
    )

    # Menu: right after Kelola pelatihan. The unique path index keeps it single.
    conn = op.get_bind()
    op.execute("UPDATE menus SET order_index = 7 WHERE path = '/master-data'")
    op.execute("UPDATE menus SET order_index = 6 WHERE path = '/coaches'")
    if conn.execute(sa.text("SELECT 1 FROM menus WHERE path = '/studio'")).first() is None:
        conn.execute(
            sa.text(
                "INSERT INTO menus (id, label, icon, path, order_index, is_active, required_permission)"
                " VALUES (:id, 'Pelatihan studio', 'ClipboardPen', '/studio', 5, true, 'training.read')"
            ),
            {"id": uuid.uuid4()},
        )


def downgrade() -> None:
    op.execute("DELETE FROM menu_roles WHERE menu_id IN (SELECT id FROM menus WHERE path = '/studio')")
    op.execute("DELETE FROM menus WHERE path = '/studio'")
    op.execute("UPDATE menus SET order_index = 5 WHERE path = '/coaches'")
    op.execute("UPDATE menus SET order_index = 6 WHERE path = '/master-data'")
    op.drop_table("training_plan_items")
    op.drop_table("training_plan_session_coaches")
    op.drop_table("training_plan_sessions")
    op.drop_table("training_plans")
