"""Honor Tahap 3 (kontrak honor-tahap3.md): koreksi slip.

- payroll_corrections: one correction request per person per run. A coach
  or linked staff member asks to fix their own draft slip (session not
  recorded, wrong duration, covered for another coach, or anything else);
  payroll.update admins accept (optionally adding a manual line in the
  same transaction) or reject it while the run is still `draf`.

Revision ID: 54e44a4f079b
Revises: a7c3f1e9d4b2
Create Date: 2026-12-30
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "54e44a4f079b"
down_revision: str | None = "a7c3f1e9d4b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "payroll_corrections",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "coach_profile_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="CASCADE"), nullable=True,
        ),
        sa.Column(
            "staff_member_id", sa.Uuid(), sa.ForeignKey("staff_members.id", ondelete="CASCADE"), nullable=True,
        ),
        sa.Column(
            "session_id", sa.Uuid(), sa.ForeignKey("training_sessions.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="menunggu"),
        sa.Column("admin_note", sa.Text(), nullable=True),
        sa.Column("resolved_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column(
            "manual_line_id", sa.Uuid(), sa.ForeignKey("payroll_manual_lines.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "(coach_profile_id IS NOT NULL) != (staff_member_id IS NOT NULL)",
            name="ck_payroll_corrections_one_person",
        ),
    )
    op.create_index("ix_payroll_corrections_run", "payroll_corrections", ["run_id"])
    op.create_index("ix_payroll_corrections_status", "payroll_corrections", ["status"])


def downgrade() -> None:
    op.drop_index("ix_payroll_corrections_status", table_name="payroll_corrections")
    op.drop_index("ix_payroll_corrections_run", table_name="payroll_corrections")
    op.drop_table("payroll_corrections")
