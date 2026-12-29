"""Honor Tahap 2 — payroll periods (kontrak honor-tahap2.md).

- payroll_runs: one per period (unique period_start), cycle/cutoff/payday
  snapshot, status draf/diajukan/disetujui, totals filled in at submit.
- payroll_manual_lines: editable while draf (lembur/bonus/kasbon/potongan/
  komponen), one of coach_profile_id/staff_member_id (CHECK).
- payroll_slips / payroll_slip_lines: the frozen snapshot written at submit
  (bank fields stored in full, masked on read by the API layer).

Revision ID: a7c3f1e9d4b2
Revises: e2a9d3c4b1f8
Create Date: 2026-12-29
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c3f1e9d4b2"
down_revision: str | None = "e2a9d3c4b1f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "payroll_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("payday", sa.Date(), nullable=False),
        sa.Column("cycle", sa.String(20), nullable=False),
        sa.Column("cutoff", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="draf"),
        sa.Column("submitted_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("submitted_at", sa.DateTime(), nullable=True),
        sa.Column("approved_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("approved_at", sa.DateTime(), nullable=True),
        sa.Column("returned_note", sa.Text(), nullable=True),
        sa.Column("total", sa.Integer(), nullable=True),
        sa.Column("total_coach", sa.Integer(), nullable=True),
        sa.Column("total_staff", sa.Integer(), nullable=True),
        sa.Column("total_bonus", sa.Integer(), nullable=True),
        sa.Column("total_potongan", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("period_start", name="uq_payroll_runs_period_start"),
    )

    op.create_table(
        "payroll_manual_lines",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "coach_profile_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="CASCADE"), nullable=True,
        ),
        sa.Column(
            "staff_member_id", sa.Uuid(), sa.ForeignKey("staff_members.id", ondelete="CASCADE"), nullable=True,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("code", sa.String(10), sa.ForeignKey("payroll_components.code", ondelete="RESTRICT"), nullable=True),
        sa.Column("qty", sa.Integer(), nullable=True),
        sa.Column("base_amount", sa.Integer(), nullable=True),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "(coach_profile_id IS NOT NULL) != (staff_member_id IS NOT NULL)",
            name="ck_payroll_manual_lines_one_person",
        ),
    )
    op.create_index("ix_payroll_manual_lines_run", "payroll_manual_lines", ["run_id"])

    op.create_table(
        "payroll_slips",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("payroll_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "coach_profile_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column(
            "staff_member_id", sa.Uuid(), sa.ForeignKey("staff_members.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("role", sa.String(100), nullable=False),
        sa.Column("scheme", sa.String(20), nullable=False),
        sa.Column("bank_name", sa.String(50), nullable=True),
        sa.Column("bank_account_number", sa.String(30), nullable=True),
        sa.Column("bank_account_holder", sa.String(100), nullable=True),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("no_checkin_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "(coach_profile_id IS NOT NULL) != (staff_member_id IS NOT NULL)",
            name="ck_payroll_slips_one_person",
        ),
        sa.UniqueConstraint("run_id", "coach_profile_id", name="uq_payroll_slips_run_coach"),
        sa.UniqueConstraint("run_id", "staff_member_id", name="uq_payroll_slips_run_staff"),
    )

    op.create_table(
        "payroll_slip_lines",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("slip_id", sa.Uuid(), sa.ForeignKey("payroll_slips.id", ondelete="CASCADE"), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("code", sa.String(10), nullable=True),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=True),
        sa.Column("rate", sa.Integer(), nullable=True),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("calc_text", sa.Text(), nullable=False),
        sa.Column("no_checkin", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_payroll_slip_lines_slip", "payroll_slip_lines", ["slip_id"])


def downgrade() -> None:
    op.drop_index("ix_payroll_slip_lines_slip", table_name="payroll_slip_lines")
    op.drop_table("payroll_slip_lines")

    op.drop_table("payroll_slips")

    op.drop_index("ix_payroll_manual_lines_run", table_name="payroll_manual_lines")
    op.drop_table("payroll_manual_lines")

    op.drop_table("payroll_runs")
