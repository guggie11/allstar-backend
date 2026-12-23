"""Komposisi tubuh (papan 3.5) — athlete_measurements.

One body-composition measurement per child per date, recorded by parents
(contract §Owner decisions 1/5). Every numeric column is an integer tenths
value (no floats): height_mm = cm×10, weight_hg = kg×10, fat_pct_x10 = %×10,
muscle_hg/skeletal_hg = kg×10. fat_kg and BMI are derived in the service,
never stored.

Revision ID: d5f7b9c1e3a2
Revises: c4e6a8b0d2f1
Create Date: 2026-12-23
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5f7b9c1e3a2"
down_revision: str | None = "c4e6a8b0d2f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "athlete_measurements",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("athlete_id", sa.Uuid(as_uuid=True), sa.ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("measured_on", sa.Date(), nullable=False),
        sa.Column("height_mm", sa.Integer(), nullable=True),
        sa.Column("weight_hg", sa.Integer(), nullable=False),
        sa.Column("fat_pct_x10", sa.SmallInteger(), nullable=True),
        sa.Column("muscle_hg", sa.Integer(), nullable=True),
        sa.Column("skeletal_hg", sa.Integer(), nullable=True),
        sa.Column("measured_by", sa.String(60), nullable=True),
        sa.Column("coach_note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("athlete_id", "measured_on", name="uq_athlete_measurements_date"),
        sa.CheckConstraint(
            "height_mm IS NULL OR (height_mm >= 500 AND height_mm <= 2200)",
            name="ck_athlete_measurements_height",
        ),
        sa.CheckConstraint("weight_hg >= 50 AND weight_hg <= 1500", name="ck_athlete_measurements_weight"),
        sa.CheckConstraint(
            "fat_pct_x10 IS NULL OR (fat_pct_x10 >= 20 AND fat_pct_x10 <= 600)",
            name="ck_athlete_measurements_fat",
        ),
        sa.CheckConstraint(
            "muscle_hg IS NULL OR (muscle_hg > 0 AND muscle_hg < weight_hg)",
            name="ck_athlete_measurements_muscle",
        ),
        sa.CheckConstraint(
            "skeletal_hg IS NULL OR (skeletal_hg > 0 AND skeletal_hg < weight_hg "
            "AND (muscle_hg IS NULL OR skeletal_hg <= muscle_hg))",
            name="ck_athlete_measurements_skeletal",
        ),
    )
    op.create_index("ix_athlete_measurements_athlete_id", "athlete_measurements", ["athlete_id"])


def downgrade() -> None:
    op.drop_index("ix_athlete_measurements_athlete_id", table_name="athlete_measurements")
    op.drop_table("athlete_measurements")
