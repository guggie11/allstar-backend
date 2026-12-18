"""self-service registration: accounts, athletes, consents

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5
Create Date: 2026-12-18
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e1f2a3b4c5d6"
down_revision: str | None = "d0e1f2a3b4c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _stamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    ]


def upgrade() -> None:
    op.create_table(
        "registrant_profiles",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("phone", sa.String(20), nullable=False),
        sa.Column("relation", sa.String(10)),
        *_stamps(),
    )
    op.create_table(
        "athletes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("is_self", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("birth_date", sa.Date(), nullable=False),
        sa.Column("sex", sa.String(1), nullable=False),
        sa.Column("experience", sa.String(20), nullable=False),
        sa.Column("previous_club", sa.String(100)),
        sa.Column("gear", sa.String(20), nullable=False),
        sa.Column("health_condition", sa.Text()),
        sa.Column("allergy", sa.Text()),
        sa.Column("injury", sa.Text()),
        sa.Column("emergency_same_as_account", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("emergency_name", sa.String(100)),
        sa.Column("emergency_phone", sa.String(20)),
        sa.Column("program_id", sa.Uuid(), sa.ForeignKey("training_programs.id", ondelete="RESTRICT"),
                  nullable=False, index=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft", index=True),
        sa.Column("reg_no", sa.String(20), unique=True),
        sa.Column("submitted_at", sa.DateTime()),
        sa.Column("media_consent", sa.Boolean(), nullable=False, server_default=sa.false()),
        *_stamps(),
    )
    op.create_table(
        "registration_consents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("athlete_id", sa.Uuid(), sa.ForeignKey("athletes.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("granted", sa.Boolean(), nullable=False),
        sa.Column("terms_version", sa.String(20), nullable=False),
        sa.Column("given_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("given_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("registration_consents")
    op.drop_table("athletes")
    op.drop_table("registrant_profiles")
