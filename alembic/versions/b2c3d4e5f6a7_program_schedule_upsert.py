"""Kelola pelatihan v7 Tahap 1: safe program schedule upsert (kontrak
kelola-pelatihan-v7.md §0-1).

training_program_slots.is_active: a slot removed from the schedule while it
already has sessions is switched off instead of deleted (the FK from
training_sessions.program_slot_id is ondelete=RESTRICT, so the old
"replace every slot" update would otherwise hit it).

training_programs.schedule_by_appointment: "Sesuai janji" (Privat, Fun
Holiday, Street Rolling) vs. a program that simply has no days chosen yet —
both render as "no slots", but the two need different blocking text, and
with zero active slots there is nothing else to tell them apart by.

Revision ID: b2c3d4e5f6a7
Revises: c1d2e3f4a5b6
Create Date: 2026-12-24
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b2c3d4e5f6a7"
down_revision: str | None = "c1d2e3f4a5b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "training_program_slots",
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column(
        "training_programs",
        sa.Column(
            "schedule_by_appointment", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    op.drop_column("training_programs", "schedule_by_appointment")
    op.drop_column("training_program_slots", "is_active")
