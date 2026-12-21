"""Keluarga & akses ayah-ibu (Tahap 2, desain v6)

Adds registrant_profiles.family_owner_id (the second linked parent) and the
family_invitations table. No data migration: there is no "Wali" data in dev
(contract §Aturan) — only the schema/validation change needs to ship.

Revision ID: d1e2f3a4b5c6
Revises: c5d6e7f8a9b0
Create Date: 2026-12-21
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d1e2f3a4b5c6"
down_revision: str | None = "c5d6e7f8a9b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "registrant_profiles",
        sa.Column("family_owner_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index(
        "uq_registrant_profiles_family_owner", "registrant_profiles", ["family_owner_id"],
        unique=True, postgresql_where=sa.text("family_owner_id IS NOT NULL"),
        sqlite_where=sa.text("family_owner_id IS NOT NULL"),
    )

    op.create_table(
        "family_invitations",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("owner_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invited_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("email", sa.String(150), nullable=False),
        sa.Column("relation", sa.String(10), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("expires_at", sa.DateTime(timezone=False), nullable=False),
        sa.Column("accepted_user_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_family_invitations_owner_id", "family_invitations", ["owner_id"])
    op.create_index(
        "uq_family_invitations_pending_owner", "family_invitations", ["owner_id"],
        unique=True, postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_family_invitations_pending_owner", table_name="family_invitations")
    op.drop_index("ix_family_invitations_owner_id", table_name="family_invitations")
    op.drop_table("family_invitations")
    op.drop_index("uq_registrant_profiles_family_owner", table_name="registrant_profiles")
    op.drop_column("registrant_profiles", "family_owner_id")
