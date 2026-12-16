"""move-up requirements per class level, and which classes a program takes

Design v3 board 09 (Kelola pelatihan). Existing installs were seeded before
these columns existed, so rows that still carry the design v3 names get the
design's values; anything the club renamed or added keeps the defaults.
Also moves Master data after the new Kelola pelatihan menu entry.

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-17
"""
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: str | None = "d4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Same values as app.core.training_seed; copied so this file never changes
# when the seed does.
PROMOTION = {
    "Swift": (75, 100, 3),
    "Canopus 1": (80, 100, 4),
    "Canopus 2": (80, 100, 4),
    "Canopus 3": (85, 100, 6),
    "Sirius": (85, 100, 6),
}
ALL = list(PROMOTION)
TAKES = {
    "Reguler Weekday": ALL,
    "Reguler Weekend": ALL,
    "Privat": ALL,
    "Fun Holiday": ["Swift"],
    "Street Rolling": ["Canopus 1", "Canopus 2", "Canopus 3", "Sirius"],
}


def upgrade() -> None:
    for name, default in (
        ("promo_attendance_pct", "80"),
        ("promo_material_pct", "100"),
        ("promo_min_months", "4"),
    ):
        op.add_column(
            "class_levels",
            sa.Column(name, sa.SmallInteger(), nullable=False, server_default=default),
        )
    op.add_column(
        "class_levels",
        sa.Column("promo_exam", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_table(
        "training_program_levels",
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("training_programs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "class_level_id",
            sa.Uuid(),
            sa.ForeignKey("class_levels.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
    )
    op.create_index(
        "ix_training_program_levels_class_level_id", "training_program_levels", ["class_level_id"]
    )

    conn = op.get_bind()
    levels = {
        name: lid for lid, name in conn.execute(sa.text("SELECT id, name FROM class_levels"))
    }
    for name, (att, mat, months) in PROMOTION.items():
        if name in levels:
            conn.execute(
                sa.text(
                    "UPDATE class_levels SET promo_attendance_pct = :a, promo_material_pct = :m,"
                    " promo_min_months = :n WHERE id = :id"
                ),
                {"a": att, "m": mat, "n": months, "id": levels[name]},
            )

    programs = {
        name: pid for pid, name in conn.execute(sa.text("SELECT id, name FROM training_programs"))
    }
    link = sa.text(
        "INSERT INTO training_program_levels (program_id, class_level_id) VALUES (:p, :l)"
    )
    for program, takes in TAKES.items():
        if program in programs:
            for name in takes:
                if name in levels:
                    conn.execute(link, {"p": programs[program], "l": levels[name]})
    # Every class a program already reserves a slot for joins it, whatever
    # its name, so no saved slot is left pointing outside its program.
    conn.execute(
        sa.text(
            "INSERT INTO training_program_levels (program_id, class_level_id)"
            " SELECT DISTINCT s.program_id, s.class_level_id FROM training_program_slots s"
            " WHERE s.class_level_id IS NOT NULL AND NOT EXISTS ("
            "  SELECT 1 FROM training_program_levels pl"
            "  WHERE pl.program_id = s.program_id AND pl.class_level_id = s.class_level_id)"
        )
    )

    # The Wednesday all-class session of design v3, for installs seeded
    # before it existed. Only when its venue is still there under that name.
    venue = conn.execute(
        sa.text("SELECT id FROM training_venues WHERE name = 'Parkir P2 Trans Studio Mall'")
    ).scalar()
    taken = conn.execute(
        sa.text("SELECT 1 FROM training_programs WHERE lower(name) = 'latihan bersama semua level'")
    ).scalar()
    if venue is not None and not taken:
        pid = uuid.uuid4()
        top = conn.execute(sa.text("SELECT coalesce(max(order_index), -1) FROM training_programs")).scalar()
        conn.execute(
            sa.text(
                "INSERT INTO training_programs (id, name, description, order_index, kind)"
                " VALUES (:id, 'Latihan bersama semua level', 'Setiap Rabu, semua level', :o, 'regular')"
            ),
            {"id": pid, "o": top + 1},
        )
        conn.execute(
            sa.text(
                "INSERT INTO training_program_slots (id, program_id, weekday, start_time, end_time, venue_id)"
                " VALUES (:id, :p, 2, '18:30', '20:30', :v)"
            ),
            {"id": uuid.uuid4(), "p": pid, "v": venue},
        )
        for lid in levels.values():
            conn.execute(link, {"p": pid, "l": lid})

    op.execute("UPDATE menus SET order_index = 5 WHERE path = '/master-data'")


def downgrade() -> None:
    op.execute("UPDATE menus SET order_index = 4 WHERE path = '/master-data'")
    op.execute(
        "DELETE FROM menu_roles WHERE menu_id IN (SELECT id FROM menus WHERE path = '/training')"
    )
    op.execute("DELETE FROM menus WHERE path = '/training'")
    # The Wednesday program stays: it is ordinary data by now.
    op.drop_index("ix_training_program_levels_class_level_id", table_name="training_program_levels")
    op.drop_table("training_program_levels")
    for name in ("promo_exam", "promo_min_months", "promo_material_pct", "promo_attendance_pct"):
        op.drop_column("class_levels", name)
