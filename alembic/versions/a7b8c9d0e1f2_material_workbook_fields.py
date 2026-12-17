"""material workbook fields and curriculum references

The club's curriculum workbook (sheet Detail Materi) carries a code, the
modality, an age group, safety notes, sources, a filming note and
readiness notes per material; sheet Referensi lists the sources.

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-17
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7b8c9d0e1f2"
down_revision: str | None = "f6a7b8c9d0e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    ("code", sa.String(20)),
    ("modality", sa.String(20)),
    ("age_group", sa.String(20)),
    ("safety_notes", sa.Text()),
    ("sources", sa.String(200)),
    ("video_note", sa.String(300)),
    ("prerequisite_note", sa.String(300)),
    ("unlock_note", sa.String(300)),
)


def upgrade() -> None:
    for name, type_ in COLUMNS:
        op.add_column("curriculum_materials", sa.Column(name, type_, nullable=True))
    op.create_unique_constraint(
        "uq_curriculum_materials_code", "curriculum_materials", ["code"]
    )
    op.create_table(
        "curriculum_references",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("code", sa.String(10), nullable=False, unique=True),
        sa.Column("author", sa.String(300), nullable=True),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("year", sa.String(20), nullable=True),
        sa.Column("used_for", sa.Text(), nullable=True),
        sa.Column("url", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("curriculum_references")
    op.drop_constraint("uq_curriculum_materials_code", "curriculum_materials", type_="unique")
    for name, _ in reversed(COLUMNS):
        op.drop_column("curriculum_materials", name)
