"""Coach & pegawai, bagian A (design v6, board 5.4): pegawai + note + asisten

- staff_members / staff_documents: pegawai tanpa kewajiban akun.
- coach_assisted_levels: level yang didampingi seorang asisten.
- coach_profiles.note: catatan per coach, sama seperti pegawai.
- Data: label menu '/coaches' dari 'Manajemen coach' menjadi 'Coach & pegawai'.

Revision ID: d7c0ac4e1f01
Revises: c5d6e7f8a9b0
Create Date: 2026-12-21
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7c0ac4e1f01"
down_revision: str | None = "c5d6e7f8a9b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("coach_profiles", sa.Column("note", sa.Text(), nullable=True))

    op.create_table(
        "coach_assisted_levels",
        sa.Column("coach_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("class_level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="CASCADE"),
                  primary_key=True, index=True),
    )

    op.create_table(
        "staff_members",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("job", sa.String(20), nullable=False),
        sa.Column("duties", sa.String(200)),
        sa.Column("phone", sa.String(30)),
        sa.Column("work_hours", sa.String(100)),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("joined_year", sa.SmallInteger()),
        sa.Column("note", sa.Text()),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), unique=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "staff_documents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("staff_id", sa.Uuid(), sa.ForeignKey("staff_members.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("valid_until", sa.Date()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    op.execute("UPDATE menus SET label = 'Coach & pegawai' WHERE path = '/coaches'")


def downgrade() -> None:
    op.execute("UPDATE menus SET label = 'Manajemen coach' WHERE path = '/coaches'")

    op.drop_table("staff_documents")
    op.drop_table("staff_members")
    op.drop_table("coach_assisted_levels")
    op.drop_column("coach_profiles", "note")
