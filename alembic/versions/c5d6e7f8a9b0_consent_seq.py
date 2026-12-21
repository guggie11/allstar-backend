"""registration_consents: seq (tie-break for "latest wins" on given_at ties)

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2026-12-21
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5d6e7f8a9b0"
down_revision: str | None = "b4c5d6e7f8a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("registration_consents", sa.Column("seq", sa.BigInteger(), nullable=True))
    # Backfill existing rows with a deterministic, increasing seq in their
    # current given_at order (id as a final tiebreak, arbitrary but stable),
    # so old data gets a real order instead of all sharing one default.
    op.execute(
        """
        UPDATE registration_consents AS rc
        SET seq = sub.rn
        FROM (
            SELECT id, ROW_NUMBER() OVER (ORDER BY given_at, id) AS rn
            FROM registration_consents
        ) AS sub
        WHERE rc.id = sub.id
        """
    )
    op.alter_column("registration_consents", "seq", nullable=False)


def downgrade() -> None:
    op.drop_column("registration_consents", "seq")
