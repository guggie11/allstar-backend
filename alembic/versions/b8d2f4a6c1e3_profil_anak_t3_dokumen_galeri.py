"""Profil anak Tahap 3 — Dokumen & Galeri foto: athlete_files table.

One row per stored file: a gallery photo (repeatable) or one of the four
document slots (birth_cert, school_card, health_letter, pas_photo — at most
one each). Partial unique indexes back both the "one per (athlete, kind)"
and the "one cover per athlete" rules straight in the database — a backstop
behind the real concurrency control, which is the athlete FOR UPDATE lock
the service layer takes before any check-then-write on these rows
(service._own_athlete_for_update; same lock the 6-contact cap uses).

Revision ID: b8d2f4a6c1e3
Revises: d1e2f3a4b5c6
Create Date: 2026-12-22
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8d2f4a6c1e3"
down_revision: str | None = "d1e2f3a4b5c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "athlete_files",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("athlete_id", sa.Uuid(as_uuid=True), sa.ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("content_type", sa.String(50), nullable=False),
        sa.Column("ext", sa.String(5), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("has_thumb", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column("is_cover", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("uploaded_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "kind IN ('gallery','birth_cert','school_card','health_letter','pas_photo')",
            name="ck_athlete_files_kind",
        ),
    )
    op.create_index("ix_athlete_files_athlete_id", "athlete_files", ["athlete_id"])
    op.create_index(
        "uq_athlete_files_doc_kind", "athlete_files", ["athlete_id", "kind"],
        unique=True, postgresql_where=sa.text("kind != 'gallery'"), sqlite_where=sa.text("kind != 'gallery'"),
    )
    op.create_index(
        "uq_athlete_files_cover", "athlete_files", ["athlete_id"],
        unique=True, postgresql_where=sa.text("is_cover"), sqlite_where=sa.text("is_cover"),
    )


def downgrade() -> None:
    op.drop_index("uq_athlete_files_cover", table_name="athlete_files")
    op.drop_index("uq_athlete_files_doc_kind", table_name="athlete_files")
    op.drop_index("ix_athlete_files_athlete_id", table_name="athlete_files")
    op.drop_table("athlete_files")
