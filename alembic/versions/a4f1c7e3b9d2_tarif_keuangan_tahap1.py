"""Keuangan Tahap 1 — Tarif (kontrak tarif.md).

- finance_tariff_versions: one full price snapshot (contract §Domain: "Price
  = monthly fee per (program, class level) pair... Tariff version = full
  snapshot"). effective_month is always the 1st of a month; status is
  computed by the service layer, never stored. cancelled_at is the only
  mutation a version ever receives.
- finance_tariff_prices: one row per open (program, class level) pair
  inside a version, RESTRICT on both sides — a program/level still priced
  somewhere cannot be deleted out from under its own tariff history.

Revision ID: a4f1c7e3b9d2
Revises: f0c81fe5da76
Create Date: 2026-12-25
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4f1c7e3b9d2"
down_revision: str | None = "f0c81fe5da76"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "finance_tariff_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("effective_month", sa.Date(), nullable=False),
        sa.Column("fee_privat_sesi", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("fee_fun_holiday", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("fee_street_rolling", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("fee_denda", sa.Integer(), nullable=True),
        sa.Column("notify_parents", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("notified_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("cancelled_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_finance_tariff_versions_effective_month", "finance_tariff_versions", ["effective_month"],
    )

    op.create_table(
        "finance_tariff_prices",
        sa.Column(
            "version_id", sa.Uuid(), sa.ForeignKey("finance_tariff_versions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "program_id", sa.Uuid(), sa.ForeignKey("training_programs.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "class_level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("amount", sa.Integer(), nullable=False),
    )
    op.create_index("ix_finance_tariff_prices_program_id", "finance_tariff_prices", ["program_id"])
    op.create_index("ix_finance_tariff_prices_class_level_id", "finance_tariff_prices", ["class_level_id"])


def downgrade() -> None:
    op.drop_index("ix_finance_tariff_prices_class_level_id", table_name="finance_tariff_prices")
    op.drop_index("ix_finance_tariff_prices_program_id", table_name="finance_tariff_prices")
    op.drop_table("finance_tariff_prices")

    op.drop_index("ix_finance_tariff_versions_effective_month", table_name="finance_tariff_versions")
    op.drop_table("finance_tariff_versions")
