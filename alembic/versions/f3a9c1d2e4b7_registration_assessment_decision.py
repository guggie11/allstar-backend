"""Tahap B pendaftaran: asesmen, penempatan & keputusan, laporan

Revision ID: f3a9c1d2e4b7
Revises: d1e2f3a4b5c6
Create Date: 2026-12-22
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3a9c1d2e4b7"
down_revision: str | None = "d1e2f3a4b5c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "athletes", sa.Column("former_member", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column(
        "athletes",
        sa.Column("former_level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column(
        "athletes",
        sa.Column("level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="RESTRICT"), nullable=True),
    )
    op.add_column("athletes", sa.Column("decision", sa.String(10), nullable=True))
    op.create_check_constraint(
        "ck_athletes_decision", "athletes", "decision IN ('terima', 'tolak')"
    )
    op.add_column(
        "athletes",
        sa.Column("decision_level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("athletes", sa.Column("first_session_date", sa.Date(), nullable=True))
    op.add_column(
        "athletes",
        sa.Column(
            "first_slot_id", sa.Uuid(),
            sa.ForeignKey("training_program_slots.id", ondelete="SET NULL"), nullable=True,
        ),
    )
    op.add_column("athletes", sa.Column("report_published_at", sa.DateTime(), nullable=True))
    op.add_column(
        "athletes", sa.Column("report_called", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.create_index("ix_athletes_former_level_id", "athletes", ["former_level_id"])
    op.create_index("ix_athletes_level_id", "athletes", ["level_id"])
    op.create_index("ix_athletes_decision_level_id", "athletes", ["decision_level_id"])
    op.create_index("ix_athletes_first_slot_id", "athletes", ["first_slot_id"])

    op.create_table(
        "registration_assessments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "athlete_id", sa.Uuid(), sa.ForeignKey("athletes.id", ondelete="CASCADE"),
            nullable=False, unique=True, index=True,
        ),
        sa.Column(
            "coach_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("coach_name", sa.String(100), nullable=True),
        sa.Column("gear_safe", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("assessed_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("assessed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "registration_assessment_scores",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "assessment_id", sa.Uuid(), sa.ForeignKey("registration_assessments.id", ondelete="CASCADE"),
            nullable=False, index=True,
        ),
        sa.Column(
            "material_id", sa.Uuid(), sa.ForeignKey("curriculum_materials.id", ondelete="SET NULL"),
            nullable=True, index=True,
        ),
        sa.Column("material_name", sa.String(150), nullable=False),
        sa.Column("tier_name", sa.String(100), nullable=False),
        sa.Column("tier_order", sa.SmallInteger(), nullable=False),
        sa.Column("score", sa.SmallInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.CheckConstraint("score >= 1 AND score <= 5", name="ck_registration_assessment_scores_range"),
        sa.UniqueConstraint("assessment_id", "material_id", name="uq_registration_assessment_scores_material"),
    )


def downgrade() -> None:
    op.drop_table("registration_assessment_scores")
    op.drop_table("registration_assessments")
    op.drop_index("ix_athletes_first_slot_id", table_name="athletes")
    op.drop_index("ix_athletes_decision_level_id", table_name="athletes")
    op.drop_index("ix_athletes_level_id", table_name="athletes")
    op.drop_index("ix_athletes_former_level_id", table_name="athletes")
    op.drop_column("athletes", "report_called")
    op.drop_column("athletes", "report_published_at")
    op.drop_column("athletes", "first_slot_id")
    op.drop_column("athletes", "first_session_date")
    op.drop_column("athletes", "decision_level_id")
    op.drop_constraint("ck_athletes_decision", "athletes", type_="check")
    op.drop_column("athletes", "decision")
    op.drop_column("athletes", "level_id")
    op.drop_column("athletes", "former_level_id")
    op.drop_column("athletes", "former_member")
