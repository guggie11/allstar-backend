"""Keuangan Tahap 2 — Kelola iuran (kontrak kelola-iuran.md).

finance_invoices: one row per (athlete, period_month) — issuing is
idempotent via UNIQUE(athlete_id, period_month) + ON CONFLICT DO NOTHING at
the service layer (contract §Issuing, "PG concurrency: two issue runs at
once -> no duplicates"). program_id/class_level_id/amount are a snapshot at
issue time; status (belum/lunas/dispensasi) is the only field later edited.

Revision ID: c0f1d2e3a4b5
Revises: b5e2d8f4a1c6
Create Date: 2026-12-25
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c0f1d2e3a4b5"
down_revision: str | None = "b5e2d8f4a1c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "finance_invoices",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "athlete_id", sa.Uuid(), sa.ForeignKey("athletes.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("period_month", sa.Date(), nullable=False),
        sa.Column(
            "program_id", sa.Uuid(), sa.ForeignKey("training_programs.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column(
            "class_level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="belum"),
        sa.Column("paid_at", sa.Date(), nullable=True),
        sa.Column("paid_note", sa.String(100), nullable=True),
        sa.Column("waived_reason", sa.Text(), nullable=True),
        sa.Column("last_reminded_at", sa.Date(), nullable=True),
        sa.Column(
            "updated_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("athlete_id", "period_month", name="uq_finance_invoices_athlete_period"),
    )
    op.create_index("ix_finance_invoices_athlete_id", "finance_invoices", ["athlete_id"])
    op.create_index("ix_finance_invoices_program_id", "finance_invoices", ["program_id"])
    op.create_index("ix_finance_invoices_class_level_id", "finance_invoices", ["class_level_id"])
    op.create_index("ix_finance_invoices_period_month", "finance_invoices", ["period_month"])
    op.create_index("ix_finance_invoices_status", "finance_invoices", ["status"])


def downgrade() -> None:
    op.drop_index("ix_finance_invoices_status", table_name="finance_invoices")
    op.drop_index("ix_finance_invoices_period_month", table_name="finance_invoices")
    op.drop_index("ix_finance_invoices_class_level_id", table_name="finance_invoices")
    op.drop_index("ix_finance_invoices_program_id", table_name="finance_invoices")
    op.drop_index("ix_finance_invoices_athlete_id", table_name="finance_invoices")
    op.drop_table("finance_invoices")
