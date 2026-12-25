"""Keuangan Tahap 3 — Pembayaran (kontrak pembayaran.md).

finance_payment_submissions: one parent (or admin-attached) transfer proof,
covering one or more invoices via the finance_payment_submission_invoices
pivot. finance_invoices gains `pending_submission_id`: the "locked for the
other parent" flag and the concurrency guard (see
app/api/v1/finance/payments_service.py module docstring).

Revision ID: d1e4f6a8b2c7
Revises: c0f1d2e3a4b5
Create Date: 2026-12-25
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d1e4f6a8b2c7"
down_revision: str | None = "c0f1d2e3a4b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "finance_payment_submissions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "family_root_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column(
            "submitted_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("sender_name", sa.String(100), nullable=False),
        sa.Column("transfer_date", sa.Date(), nullable=False),
        sa.Column("total_amount", sa.Integer(), nullable=False),
        sa.Column("reference", sa.String(60), nullable=False),
        sa.Column("proof_content_type", sa.String(40), nullable=False),
        sa.Column("proof_ext", sa.String(10), nullable=False),
        sa.Column("proof_size_bytes", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="menunggu"),
        sa.Column("reject_reason", sa.Text(), nullable=True),
        sa.Column(
            "reviewed_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("receipt_no", sa.String(20), nullable=True, unique=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_finance_payment_submissions_status", "finance_payment_submissions", ["status"],
    )
    op.create_index(
        "ix_finance_payment_submissions_family_root", "finance_payment_submissions", ["family_root_user_id"],
    )

    op.create_table(
        "finance_payment_submission_invoices",
        sa.Column(
            "submission_id", sa.Uuid(),
            sa.ForeignKey("finance_payment_submissions.id", ondelete="CASCADE"), primary_key=True,
        ),
        sa.Column(
            "invoice_id", sa.Uuid(),
            sa.ForeignKey("finance_invoices.id", ondelete="RESTRICT"), primary_key=True,
        ),
    )
    op.create_index(
        "ix_finance_payment_submission_invoices_invoice_id",
        "finance_payment_submission_invoices", ["invoice_id"],
    )

    op.add_column(
        "finance_invoices",
        sa.Column(
            "pending_submission_id", sa.Uuid(),
            sa.ForeignKey("finance_payment_submissions.id", ondelete="SET NULL"), nullable=True,
        ),
    )
    op.create_index(
        "ix_finance_invoices_pending_submission_id", "finance_invoices", ["pending_submission_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_finance_invoices_pending_submission_id", table_name="finance_invoices")
    op.drop_column("finance_invoices", "pending_submission_id")
    op.drop_index(
        "ix_finance_payment_submission_invoices_invoice_id",
        table_name="finance_payment_submission_invoices",
    )
    op.drop_table("finance_payment_submission_invoices")
    op.drop_index("ix_finance_payment_submissions_family_root", table_name="finance_payment_submissions")
    op.drop_index("ix_finance_payment_submissions_status", table_name="finance_payment_submissions")
    op.drop_table("finance_payment_submissions")
