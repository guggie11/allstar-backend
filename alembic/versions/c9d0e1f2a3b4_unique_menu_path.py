"""one menu per page: unique menus.path

Two workers seeding at boot created the same menu twice (issue #9). Merge
any duplicates into the oldest row, then make the path unique so it cannot
happen again.

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-18
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9d0e1f2a3b4"
down_revision: str | None = "b8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WHERE = "path IS NOT NULL AND path <> ''"


def upgrade() -> None:
    conn = op.get_bind()
    dupes = conn.execute(sa.text(
        f"SELECT path FROM menus WHERE {WHERE} GROUP BY path HAVING count(*) > 1"
    )).scalars().all()
    for path in dupes:
        ids = conn.execute(sa.text(
            "SELECT id FROM menus WHERE path = :p ORDER BY created_at, id"
        ), {"p": path}).scalars().all()
        keep, extra = ids[0], ids[1:]
        for gone in extra:
            # Children and role grants move to the row that stays.
            conn.execute(sa.text("UPDATE menus SET parent_id = :k WHERE parent_id = :g"), {"k": keep, "g": gone})
            conn.execute(sa.text(
                "INSERT INTO menu_roles (menu_id, role_id) SELECT :k, role_id FROM menu_roles"
                " WHERE menu_id = :g AND role_id NOT IN (SELECT role_id FROM menu_roles WHERE menu_id = :k)"
            ), {"k": keep, "g": gone})
            conn.execute(sa.text("DELETE FROM menus WHERE id = :g"), {"g": gone})
    op.create_index(
        "uq_menus_path", "menus", ["path"], unique=True,
        postgresql_where=sa.text(WHERE), sqlite_where=sa.text(WHERE),
    )


def downgrade() -> None:
    # One way only: the merged duplicates are gone and are not recreated.
    op.drop_index("uq_menus_path", table_name="menus")
