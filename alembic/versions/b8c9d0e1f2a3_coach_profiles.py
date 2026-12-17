"""coach profiles (design v3, board 10: Manajemen coach)

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-17
"""
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8c9d0e1f2a3"
down_revision: str | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _stamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    ]


def upgrade() -> None:
    op.create_table(
        "coach_profiles",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("position", sa.String(20), nullable=False, server_default="coach"),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("specialization", sa.String(200)),
        sa.Column("phone", sa.String(30)),
        sa.Column("experience", sa.String(100)),
        sa.Column("bio", sa.Text()),
        sa.Column("joined_year", sa.SmallInteger()),
        sa.Column("is_public", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("public_order", sa.Integer(), nullable=False, server_default="0"),
        *_stamps(),
    )
    op.create_table(
        "coach_profile_disciplines",
        sa.Column("coach_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("discipline_id", sa.Uuid(),
                  sa.ForeignKey("training_disciplines.id", ondelete="CASCADE"), primary_key=True,
                  index=True),
    )
    op.create_table(
        "coach_profile_programs",
        sa.Column("coach_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("program_id", sa.Uuid(),
                  sa.ForeignKey("training_programs.id", ondelete="CASCADE"), primary_key=True,
                  index=True),
    )
    op.create_table(
        "coach_certifications",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("coach_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("valid_until", sa.Date()),
        *_stamps(),
    )

    # Menu: after Kelola pelatihan, before Master data. Seeded on boot for
    # new installs; added here once so two booting workers cannot both add it.
    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM menus WHERE path = '/coaches'")).first() is None:
        conn.execute(
            sa.text(
                "INSERT INTO menus (id, label, icon, path, order_index, is_active, required_permission)"
                " VALUES (:id, 'Manajemen coach', 'UserCog', '/coaches', 5, true, 'training.read')"
            ),
            {"id": uuid.uuid4()},
        )
    op.execute("UPDATE menus SET order_index = 6 WHERE path = '/master-data'")


def downgrade() -> None:
    op.execute("UPDATE menus SET order_index = 5 WHERE path = '/master-data'")
    op.execute("DELETE FROM menu_roles WHERE menu_id IN (SELECT id FROM menus WHERE path = '/coaches')")
    op.execute("DELETE FROM menus WHERE path = '/coaches'")
    op.drop_table("coach_certifications")
    op.drop_table("coach_profile_programs")
    op.drop_table("coach_profile_disciplines")
    op.drop_table("coach_profiles")
