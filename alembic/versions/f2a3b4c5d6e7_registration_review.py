"""admin registration review — Tahap A: trial_sessions, athlete review columns

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-20
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2a3b4c5d6e7"
down_revision: str | None = "e1f2a3b4c5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "trial_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_slot_id", sa.Uuid(),
            sa.ForeignKey("training_program_slots.id", ondelete="RESTRICT"),
            nullable=False, index=True,
        ),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("capacity", sa.Integer(), nullable=False, server_default="6"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("program_slot_id", "date", name="uq_trial_sessions_slot_date"),
        sa.CheckConstraint("capacity >= 1 AND capacity <= 30", name="ck_trial_sessions_capacity_range"),
    )

    op.add_column("athletes", sa.Column("review_checks", sa.JSON(), nullable=False, server_default="{}"))
    op.add_column(
        "athletes",
        sa.Column("trial_session_id", sa.Uuid(), sa.ForeignKey("trial_sessions.id", ondelete="SET NULL"),
                  nullable=True),
    )
    op.add_column(
        "athletes",
        sa.Column("trial_coach_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="SET NULL"),
                  nullable=True),
    )
    op.add_column("athletes", sa.Column("trial_contacted", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("athletes", sa.Column("trial_attended", sa.Boolean(), nullable=True))
    op.add_column("athletes", sa.Column("trial_absences", sa.SmallInteger(), nullable=False, server_default="0"))
    op.add_column("athletes", sa.Column("trial_scheduled_at", sa.DateTime(), nullable=True))
    op.add_column("athletes", sa.Column("decision_reason", sa.String(100), nullable=True))
    op.add_column("athletes", sa.Column("decision_note", sa.Text(), nullable=True))
    op.add_column("athletes", sa.Column("decided_at", sa.DateTime(), nullable=True))
    op.add_column(
        "athletes",
        sa.Column("decided_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_athletes_trial_session_id", "athletes", ["trial_session_id"])
    op.create_index("ix_athletes_trial_coach_id", "athletes", ["trial_coach_id"])


def downgrade() -> None:
    op.drop_index("ix_athletes_trial_coach_id", table_name="athletes")
    op.drop_index("ix_athletes_trial_session_id", table_name="athletes")
    op.drop_column("athletes", "decided_by")
    op.drop_column("athletes", "decided_at")
    op.drop_column("athletes", "decision_note")
    op.drop_column("athletes", "decision_reason")
    op.drop_column("athletes", "trial_scheduled_at")
    op.drop_column("athletes", "trial_absences")
    op.drop_column("athletes", "trial_attended")
    op.drop_column("athletes", "trial_contacted")
    op.drop_column("athletes", "trial_coach_id")
    op.drop_column("athletes", "trial_session_id")
    op.drop_column("athletes", "review_checks")
    op.drop_table("trial_sessions")
