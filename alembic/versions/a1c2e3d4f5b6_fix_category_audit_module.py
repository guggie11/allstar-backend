"""fix the misspelled audit module of category mutations

Five category endpoints audited under "categorys", so a filter on
"categories" found none of them. The code now writes "categories"; this
moves the rows already written.

The downgrade leaves the data alone on purpose: after the upgrade, rows
that were misspelled and rows written correctly look the same, so turning
them back would misspell correct rows too.

Revision ID: a1c2e3d4f5b6
Revises: c8a7b6d5e4f3
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1c2e3d4f5b6"
down_revision: str | None = "c8a7b6d5e4f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE audit_logs SET module = 'categories' WHERE module = 'categorys'"
        )
    )


def downgrade() -> None:
    pass
