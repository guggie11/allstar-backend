"""Jadwal latihan (3.2) — orang tua/atlet (kontrak jadwal-latihan.md).

Family RSVP ("Konfirmasi hadir") and family-submitted izin both live on the
SAME `session_attendance` row the coach already sees, per the contract — two
small columns, not a new table:

- `rsvp_confirmed`: the family's planned-attendance flag. Information only;
  it never marks attendance (that stays with the coach / Check-in HP).
- `izin_by_family`: true only while the CURRENT `status='izin'` was set by a
  family member through this feature, not a coach through Sesi latihan. The
  family may only cancel their own izin (back to `belum`), and only before
  the session starts; a coach-recorded izin (or hadir/telat/alpa) can never
  be overwritten by the family. Reusing `checked_in_by`/`checked_in_at` for
  "who/when" (coach actions already use the same two columns the same way).

Revision ID: c3b1e5f7a9d4
Revises: 54e44a4f079b
Create Date: 2026-12-30
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3b1e5f7a9d4"
down_revision: str | None = "54e44a4f079b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "session_attendance",
        sa.Column("rsvp_confirmed", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column(
        "session_attendance",
        sa.Column("izin_by_family", sa.Boolean(), nullable=False, server_default="false"),
    )


def downgrade() -> None:
    op.drop_column("session_attendance", "izin_by_family")
    op.drop_column("session_attendance", "rsvp_confirmed")
