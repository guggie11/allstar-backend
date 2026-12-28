"""Honor Tahap 1 — Kontrak & honor per orang + Komponen honor + pengaturan
siklus (kontrak honor-tahap1.md).

- payroll_settings: versioned pay-cycle config, `effective_from` is the
  "at or before today" lookup key, same pattern as finance_tariff_versions.
- payroll_components: the 15-row honor catalogue (code is the PK — the
  codes are fixed, human-readable identifiers, not surrogate UUIDs).
- payroll_contracts: versioned per-person contract, exactly one of
  coach_profile_id/staff_member_id (CHECK), RESTRICT on both FKs so a
  coach/staff deletion cannot silently erase payroll history.
- payroll_contract_components: one honor component per contract version,
  RESTRICT on the component code (catalogue rows are seeded, never deleted).

Revision ID: e2a9d3c4b1f8
Revises: d1e4f6a8b2c7
Create Date: 2026-12-28
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2a9d3c4b1f8"
down_revision: str | None = "d1e4f6a8b2c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "payroll_settings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("cycle", sa.String(20), nullable=False),
        sa.Column("cutoff", sa.String(20), nullable=False),
        sa.Column("payday", sa.String(20), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_payroll_settings_effective_from", "payroll_settings", ["effective_from"])

    op.create_table(
        "payroll_components",
        sa.Column("code", sa.String(10), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("unit", sa.String(20), nullable=True),
        sa.Column("source", sa.String(60), nullable=False),
        sa.Column("audience", sa.String(10), nullable=False),
        sa.Column("default_rate", sa.Integer(), nullable=True),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "payroll_contracts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "coach_profile_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column(
            "staff_member_id", sa.Uuid(), sa.ForeignKey("staff_members.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("contract_until", sa.Date(), nullable=True),
        sa.Column("bank_name", sa.String(50), nullable=True),
        sa.Column("bank_account_number", sa.String(30), nullable=True),
        sa.Column("bank_account_holder", sa.String(100), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "(coach_profile_id IS NOT NULL) != (staff_member_id IS NOT NULL)",
            name="ck_payroll_contracts_one_person",
        ),
    )
    op.create_index(
        "ix_payroll_contracts_coach_effective", "payroll_contracts", ["coach_profile_id", "effective_from"],
    )
    op.create_index(
        "ix_payroll_contracts_staff_effective", "payroll_contracts", ["staff_member_id", "effective_from"],
    )

    op.create_table(
        "payroll_contract_components",
        sa.Column(
            "contract_id", sa.Uuid(), sa.ForeignKey("payroll_contracts.id", ondelete="CASCADE"), primary_key=True,
        ),
        sa.Column(
            "code", sa.String(10), sa.ForeignKey("payroll_components.code", ondelete="RESTRICT"), primary_key=True,
        ),
        sa.Column("amount", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("payroll_contract_components")

    op.drop_index("ix_payroll_contracts_staff_effective", table_name="payroll_contracts")
    op.drop_index("ix_payroll_contracts_coach_effective", table_name="payroll_contracts")
    op.drop_table("payroll_contracts")

    op.drop_table("payroll_components")

    op.drop_index("ix_payroll_settings_effective_from", table_name="payroll_settings")
    op.drop_table("payroll_settings")
