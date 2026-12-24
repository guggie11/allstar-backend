"""Kelola pelatihan v7 — review fix B1: reject duplicate active program
slots at the DB level (kontrak kelola-pelatihan-v7.md §0-1, independent
review REQUEST_CHANGES).

Two active slots sharing the same (program_id, weekday, class_level_id) —
or both NULL class_level_id ("semua level") on the same (program_id,
weekday) — would both keep generating a session every week with the §0
upsert having no way to tell them apart (it keys on exactly that tuple).
The application now rejects a payload that would create this (422), but a
dev database already carrying duplicates from before that fix must be
caught here rather than silently let two rows live under one index.

Revision ID: f0c81fe5da76
Revises: b2c3d4e5f6a7
Create Date: 2026-12-24
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f0c81fe5da76"
down_revision: str | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()

    dup_level = conn.execute(sa.text(
        "SELECT program_id, weekday, class_level_id, COUNT(*) AS n "
        "FROM training_program_slots "
        "WHERE is_active AND class_level_id IS NOT NULL "
        "GROUP BY program_id, weekday, class_level_id HAVING COUNT(*) > 1"
    )).fetchall()
    dup_combined = conn.execute(sa.text(
        "SELECT program_id, weekday, COUNT(*) AS n "
        "FROM training_program_slots "
        "WHERE is_active AND class_level_id IS NULL "
        "GROUP BY program_id, weekday HAVING COUNT(*) > 1"
    )).fetchall()
    if dup_level or dup_combined:
        raise RuntimeError(
            "training_program_slots punya slot AKTIF duplikat untuk "
            "(program_id, weekday, class_level_id) — tidak bisa memasang unique "
            "index sebelum ini dibersihkan (nonaktifkan salah satu duplikat per "
            "baris, atau hapus kalau belum ada sesi). Baris level spesifik: "
            f"{[tuple(r) for r in dup_level]!r}. Baris gabungan (semua level, "
            f"class_level_id NULL): {[tuple(r) for r in dup_combined]!r}."
        )

    op.create_index(
        "uq_program_slots_active_level", "training_program_slots",
        ["program_id", "weekday", "class_level_id"], unique=True,
        postgresql_where=sa.text("is_active AND class_level_id IS NOT NULL"),
        sqlite_where=sa.text("is_active AND class_level_id IS NOT NULL"),
    )
    op.create_index(
        "uq_program_slots_active_combined", "training_program_slots",
        ["program_id", "weekday"], unique=True,
        postgresql_where=sa.text("is_active AND class_level_id IS NULL"),
        sqlite_where=sa.text("is_active AND class_level_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_program_slots_active_combined", table_name="training_program_slots")
    op.drop_index("uq_program_slots_active_level", table_name="training_program_slots")
