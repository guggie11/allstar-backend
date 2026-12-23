"""Riwayat lomba (papan 3.6) — athlete_races, athlete_race_results, race files.

No verification state (contract §Owner decisions 1): results reported by
parents count immediately. One race may have several events — a race name
(case/space-insensitive)+date is unique per athlete; one event is unique per
race. athlete_files gains a 'race' kind (repeatable, like gallery) and a
nullable race_id so deleting a race cascades its attachments.

Revision ID: c4e6a8b0d2f1
Revises: b8d2f4a6c1e3
Create Date: 2026-12-23
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4e6a8b0d2f1"
down_revision: str | None = "b8d2f4a6c1e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "athlete_races",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("athlete_id", sa.Uuid(as_uuid=True), sa.ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("name_key", sa.String(150), nullable=False),
        sa.Column("race_date", sa.Date(), nullable=False),
        sa.Column("location", sa.String(150), nullable=True),
        sa.Column("coach_note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("athlete_id", "name_key", "race_date", name="uq_athlete_races_name_date"),
    )
    op.create_index("ix_athlete_races_athlete_id", "athlete_races", ["athlete_id"])

    op.create_table(
        "athlete_race_results",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("race_id", sa.Uuid(as_uuid=True), sa.ForeignKey("athlete_races.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event", sa.String(30), nullable=False),
        sa.Column("time_ms", sa.Integer(), nullable=True),
        sa.Column("result_text", sa.String(50), nullable=True),
        sa.Column("rank", sa.SmallInteger(), nullable=True),
        sa.Column("field_size", sa.SmallInteger(), nullable=True),
        sa.Column("medal", sa.String(10), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("race_id", "event", name="uq_athlete_race_results_race_event"),
        sa.CheckConstraint(
            "event IN ('sprint_200','m500','m1000','classic_slalom','speed_slalom','battle_slide')",
            name="ck_athlete_race_results_event",
        ),
        sa.CheckConstraint("medal IS NULL OR medal IN ('emas','perak','perunggu')", name="ck_athlete_race_results_medal"),
        sa.CheckConstraint("time_ms IS NULL OR time_ms > 0", name="ck_athlete_race_results_time_ms_positive"),
        sa.CheckConstraint("rank IS NULL OR rank >= 1", name="ck_athlete_race_results_rank"),
        sa.CheckConstraint(
            "field_size IS NULL OR rank IS NULL OR field_size >= rank", name="ck_athlete_race_results_field_size"
        ),
    )
    op.create_index("ix_athlete_race_results_race_id", "athlete_race_results", ["race_id"])

    # ── athlete_files: 'race' kind + race_id, partial unique index widened ──
    op.add_column(
        "athlete_files",
        sa.Column("race_id", sa.Uuid(as_uuid=True), sa.ForeignKey("athlete_races.id", ondelete="CASCADE"), nullable=True),
    )
    op.create_index("ix_athlete_files_race_id", "athlete_files", ["race_id"])

    op.drop_index("uq_athlete_files_doc_kind", table_name="athlete_files")
    op.drop_constraint("ck_athlete_files_kind", "athlete_files", type_="check")
    op.create_check_constraint(
        "ck_athlete_files_kind", "athlete_files",
        "kind IN ('gallery','birth_cert','school_card','health_letter','pas_photo','race')",
    )
    op.create_index(
        "uq_athlete_files_doc_kind", "athlete_files", ["athlete_id", "kind"],
        unique=True,
        postgresql_where=sa.text("kind NOT IN ('gallery', 'race')"),
        sqlite_where=sa.text("kind NOT IN ('gallery', 'race')"),
    )


def downgrade() -> None:
    op.drop_index("uq_athlete_files_doc_kind", table_name="athlete_files")
    op.drop_constraint("ck_athlete_files_kind", "athlete_files", type_="check")
    op.create_check_constraint(
        "ck_athlete_files_kind", "athlete_files",
        "kind IN ('gallery','birth_cert','school_card','health_letter','pas_photo')",
    )
    op.create_index(
        "uq_athlete_files_doc_kind", "athlete_files", ["athlete_id", "kind"],
        unique=True,
        postgresql_where=sa.text("kind != 'gallery'"),
        sqlite_where=sa.text("kind != 'gallery'"),
    )
    op.drop_index("ix_athlete_files_race_id", table_name="athlete_files")
    op.drop_column("athlete_files", "race_id")

    op.drop_index("ix_athlete_race_results_race_id", table_name="athlete_race_results")
    op.drop_table("athlete_race_results")
    op.drop_index("ix_athlete_races_athlete_id", table_name="athlete_races")
    op.drop_table("athlete_races")
