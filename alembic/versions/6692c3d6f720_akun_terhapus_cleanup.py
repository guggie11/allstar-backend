"""Akun terhapus: bersihkan coach_profiles dan staff_members (issue #36).

Data migration for accounts already soft-deleted before this fix existed
(dev has one: Kresna). Mirrors what delete_user now does in the same
transaction as the soft delete: hide the coach profile from the public
landing page (is_public=False, public_order=0), renumber whoever else is
still public, and unlink any staff_members row pointing at the deleted
account (the pegawai record stays, now "tanpa akun").

Idempotent: running it again finds no newly-deleted accounts to touch and
is a no-op. Downgrade is a no-op too — restoring a deleted account's public
coach visibility or staff link is a judgement call for an admin, not
something this migration auto-reverses.

Revision ID: 6692c3d6f720
Revises: d5f7b9c1e3a2
Create Date: 2026-12-23
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6692c3d6f720"
down_revision: str | None = "d5f7b9c1e3a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    meta = sa.MetaData()
    users = sa.Table("users", meta, autoload_with=bind)
    coach_profiles = sa.Table("coach_profiles", meta, autoload_with=bind)
    staff_members = sa.Table("staff_members", meta, autoload_with=bind)

    deleted_user_ids = [
        row[0]
        for row in bind.execute(sa.select(users.c.id).where(users.c.deleted_at.is_not(None)))
    ]
    if not deleted_user_ids:
        return

    # Any coach profile tied to a deleted account still showing publicly.
    hidden_coach_ids = [
        row[0]
        for row in bind.execute(
            sa.select(coach_profiles.c.id).where(
                coach_profiles.c.user_id.in_(deleted_user_ids),
                coach_profiles.c.is_public.is_(True),
            )
        )
    ]

    bind.execute(
        coach_profiles.update()
        .where(coach_profiles.c.user_id.in_(deleted_user_ids))
        .values(is_public=False, public_order=0)
    )

    if hidden_coach_ids:
        remaining = bind.execute(
            sa.select(coach_profiles.c.id)
            .where(coach_profiles.c.is_public.is_(True))
            .order_by(coach_profiles.c.public_order)
        ).fetchall()
        for order, row in enumerate(remaining, start=1):
            bind.execute(
                coach_profiles.update().where(coach_profiles.c.id == row[0]).values(public_order=order)
            )

    # Unlink staff rows pointing at a deleted account; the pegawai record stays.
    bind.execute(
        staff_members.update()
        .where(staff_members.c.user_id.in_(deleted_user_ids))
        .values(user_id=None)
    )


def downgrade() -> None:
    # No-op: re-publishing a deleted account's coach profile or re-linking a
    # staff record is a judgement call for an admin, not an auto-reversal.
    pass
