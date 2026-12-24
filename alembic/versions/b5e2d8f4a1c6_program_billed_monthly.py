"""Keuangan Tahap 1 — Tarif, owner fix (25 Des 2026): training_programs.

Only Weekday/Weekend/Privat belong in the monthly tariff matrix — Fun
Holiday and Street Rolling are per-participant "biaya lain", not a monthly
price. `kind` alone cannot tell these apart from "Latihan bersama semua
level", which is `kind='regular'` but the owner says is NOT billed
separately (it is part of Weekday/Weekend), so this needs its own column
rather than a read-time derivation from `kind`.

Backfill: billed_monthly = true for kind IN ('regular', 'private'), false
otherwise (seasonal/event) — then the one named exception, "Latihan
bersama semua level", is flipped back to false. Reversible: the column is
simply dropped; nothing else depended on it yet (this ships in the same
feature branch as finance_tariff_* before either reaches main).

Revision ID: b5e2d8f4a1c6
Revises: a4f1c7e3b9d2
Create Date: 2026-12-25
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5e2d8f4a1c6"
down_revision: str | None = "a4f1c7e3b9d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "training_programs",
        sa.Column("billed_monthly", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.execute(
        "UPDATE training_programs SET billed_monthly = (kind IN ('regular', 'private'))"
    )
    op.execute(
        "UPDATE training_programs SET billed_monthly = false "
        "WHERE lower(name) = 'latihan bersama semua level'"
    )


def downgrade() -> None:
    op.drop_column("training_programs", "billed_monthly")
