"""Sesi latihan (4.4) + Dashboard coach (4.1), Tahap 1.

training_sessions (generated from program slots, one per slot+date),
training_session_coaches (masuk/pulang), session_attendance,
session_scores, session_events (history after send + key actions).

Revision ID: a1b2c3d4e5f6
Revises: d14bfd8e638d
Create Date: 2026-12-24
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c1d2e3f4a5b6"
down_revision: str | None = "d14bfd8e638d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "training_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "program_slot_id", sa.Uuid(),
            sa.ForeignKey("training_program_slots.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column(
            "class_level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="RESTRICT"), nullable=True,
        ),
        sa.Column(
            "program_id", sa.Uuid(), sa.ForeignKey("training_programs.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column(
            "venue_id", sa.Uuid(), sa.ForeignKey("training_venues.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column(
            "plan_session_id", sa.Uuid(),
            sa.ForeignKey("training_plan_sessions.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("status", sa.String(20), nullable=False, server_default="terjadwal"),
        sa.Column("cancel_reason", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("incident", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("incident_note", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("sent_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("roster_opened_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("program_slot_id", "date", name="uq_training_sessions_slot_date"),
    )
    op.create_index("ix_training_sessions_program_slot_id", "training_sessions", ["program_slot_id"])
    op.create_index("ix_training_sessions_class_level_id", "training_sessions", ["class_level_id"])
    op.create_index("ix_training_sessions_program_id", "training_sessions", ["program_id"])
    op.create_index("ix_training_sessions_venue_id", "training_sessions", ["venue_id"])
    op.create_index("ix_training_sessions_plan_session_id", "training_sessions", ["plan_session_id"])
    op.create_index("ix_training_sessions_status", "training_sessions", ["status"])
    op.create_index("ix_training_sessions_date", "training_sessions", ["date"])

    op.create_table(
        "training_session_coaches",
        sa.Column(
            "session_id", sa.Uuid(), sa.ForeignKey("training_sessions.id", ondelete="CASCADE"), primary_key=True,
        ),
        sa.Column(
            "coach_profile_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("masuk_at", sa.DateTime(), nullable=True),
        sa.Column("pulang_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_training_session_coaches_coach_profile_id", "training_session_coaches", ["coach_profile_id"]
    )

    op.create_table(
        "session_attendance",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "session_id", sa.Uuid(), sa.ForeignKey("training_sessions.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("athlete_id", sa.Uuid(), sa.ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="belum"),
        sa.Column("checked_in_at", sa.DateTime(), nullable=True),
        sa.Column("checked_in_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("izin_reason", sa.Text(), nullable=True),
        sa.UniqueConstraint("session_id", "athlete_id", name="uq_session_attendance_session_athlete"),
    )
    op.create_index("ix_session_attendance_session_id", "session_attendance", ["session_id"])
    op.create_index("ix_session_attendance_athlete_id", "session_attendance", ["athlete_id"])

    op.create_table(
        "session_scores",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "session_id", sa.Uuid(), sa.ForeignKey("training_sessions.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("athlete_id", sa.Uuid(), sa.ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "material_id", sa.Uuid(), sa.ForeignKey("curriculum_materials.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("score", sa.SmallInteger(), nullable=False),
        sa.Column("by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint(
            "session_id", "athlete_id", "material_id", name="uq_session_scores_session_athlete_material"
        ),
        sa.CheckConstraint("score >= 1 AND score <= 5", name="ck_session_scores_range"),
    )
    op.create_index("ix_session_scores_session_id", "session_scores", ["session_id"])
    op.create_index("ix_session_scores_athlete_id", "session_scores", ["athlete_id"])
    op.create_index("ix_session_scores_material_id", "session_scores", ["material_id"])

    op.create_table(
        "session_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "session_id", sa.Uuid(), sa.ForeignKey("training_sessions.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("field", sa.String(50), nullable=True),
        sa.Column("from_value", sa.String(200), nullable=True),
        sa.Column("to_value", sa.String(200), nullable=True),
        sa.Column("at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_session_events_session_id", "session_events", ["session_id"])


def downgrade() -> None:
    op.drop_index("ix_session_events_session_id", table_name="session_events")
    op.drop_table("session_events")
    op.drop_index("ix_session_scores_material_id", table_name="session_scores")
    op.drop_index("ix_session_scores_athlete_id", table_name="session_scores")
    op.drop_index("ix_session_scores_session_id", table_name="session_scores")
    op.drop_table("session_scores")
    op.drop_index("ix_session_attendance_athlete_id", table_name="session_attendance")
    op.drop_index("ix_session_attendance_session_id", table_name="session_attendance")
    op.drop_table("session_attendance")
    op.drop_index(
        "ix_training_session_coaches_coach_profile_id", table_name="training_session_coaches"
    )
    op.drop_table("training_session_coaches")
    op.drop_index("ix_training_sessions_date", table_name="training_sessions")
    op.drop_index("ix_training_sessions_status", table_name="training_sessions")
    op.drop_index("ix_training_sessions_plan_session_id", table_name="training_sessions")
    op.drop_index("ix_training_sessions_venue_id", table_name="training_sessions")
    op.drop_index("ix_training_sessions_program_id", table_name="training_sessions")
    op.drop_index("ix_training_sessions_class_level_id", table_name="training_sessions")
    op.drop_index("ix_training_sessions_program_slot_id", table_name="training_sessions")
    op.drop_table("training_sessions")
