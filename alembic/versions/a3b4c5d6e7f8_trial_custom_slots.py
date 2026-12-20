"""slot khusus (custom trial slots): nullable program_slot_id, own time/venue

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
Create Date: 2026-12-20
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3b4c5d6e7f8"
down_revision: str | None = "f2a3b4c5d6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CUSTOM_CHECK = (
    "(program_slot_id IS NOT NULL) OR "
    "(start_time IS NOT NULL AND end_time IS NOT NULL AND venue_id IS NOT NULL AND end_time > start_time)"
)


def upgrade() -> None:
    op.alter_column("trial_sessions", "program_slot_id", existing_type=sa.Uuid(), nullable=True)
    op.add_column("trial_sessions", sa.Column("start_time", sa.Time(), nullable=True))
    op.add_column("trial_sessions", sa.Column("end_time", sa.Time(), nullable=True))
    op.add_column(
        "trial_sessions",
        sa.Column("venue_id", sa.Uuid(), sa.ForeignKey("training_venues.id", ondelete="RESTRICT"), nullable=True),
    )
    op.add_column(
        "trial_sessions",
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_trial_sessions_venue_id", "trial_sessions", ["venue_id"])
    op.create_check_constraint("ck_trial_sessions_custom_fields", "trial_sessions", _CUSTOM_CHECK)
    # Two admins racing to create "the same" slot khusus (same date, hours, venue)
    # must not both win: the app-level duplicate check alone has a race window,
    # so the database itself refuses a second row. NULL is only equal to itself
    # under this partial index's own scope (program_slot_id IS NULL), so slot
    # program rows (program_slot_id set) are untouched by it.
    op.create_index(
        "uq_trial_sessions_custom_slot",
        "trial_sessions",
        ["date", "start_time", "end_time", "venue_id"],
        unique=True,
        postgresql_where=sa.text("program_slot_id IS NULL"),
        sqlite_where=sa.text("program_slot_id IS NULL"),
    )


def downgrade() -> None:
    # Slot khusus still in use (an athlete booked against it) are kept: dropping
    # them silently would erase a real booking. Fail loudly instead so whoever
    # runs the downgrade can decide (reschedule those athletes, or stop).
    conn = op.get_bind()
    in_use = conn.execute(
        sa.text(
            "SELECT count(*) FROM trial_sessions ts "
            "JOIN athletes a ON a.trial_session_id = ts.id "
            "WHERE ts.program_slot_id IS NULL"
        )
    ).scalar_one()
    if in_use:
        raise RuntimeError(
            f"Tidak bisa turun: {in_use} atlet masih memakai slot khusus (trial_sessions.program_slot_id IS NULL). "
            "Jadwalkan ulang atau lepas slot mereka dulu sebelum menurunkan migrasi ini."
        )

    op.drop_index("uq_trial_sessions_custom_slot", table_name="trial_sessions")
    op.drop_constraint("ck_trial_sessions_custom_fields", "trial_sessions", type_="check")
    op.execute("DELETE FROM trial_sessions WHERE program_slot_id IS NULL")
    op.drop_index("ix_trial_sessions_venue_id", table_name="trial_sessions")
    op.drop_column("trial_sessions", "created_by")
    op.drop_column("trial_sessions", "venue_id")
    op.drop_column("trial_sessions", "end_time")
    op.drop_column("trial_sessions", "start_time")
    op.alter_column("trial_sessions", "program_slot_id", existing_type=sa.Uuid(), nullable=False)
