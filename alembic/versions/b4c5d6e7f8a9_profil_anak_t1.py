"""profil anak tahap 1: athlete_profiles, athlete_contacts, athlete_injuries

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8
Create Date: 2026-12-21
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4c5d6e7f8a9"
down_revision: str | None = "a3b4c5d6e7f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: registration_consents kinds this migration adds (contract: profil-anak-t1 §Backend).
_NEW_CONSENT_KINDS = ("internal", "external_race", "ai")


def upgrade() -> None:
    op.create_table(
        "athlete_profiles",
        sa.Column("athlete_id", sa.Uuid(as_uuid=True), sa.ForeignKey("athletes.id", ondelete="CASCADE"),
                   primary_key=True),
        sa.Column("nickname", sa.String(30), nullable=True),
        sa.Column("birth_place", sa.String(60), nullable=True),
        sa.Column("address", sa.String(200), nullable=True),
        sa.Column("dominant_hand", sa.String(10), nullable=True),
        sa.Column("general_updated_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("general_updated_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"),
                   nullable=True),
        sa.Column("school_name", sa.String(100), nullable=True),
        sa.Column("school_grade", sa.String(30), nullable=True),
        sa.Column("school_pickup", sa.String(60), nullable=True),
        sa.Column("school_note", sa.String(300), nullable=True),
        sa.Column("school_updated_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("school_updated_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"),
                   nullable=True),
        sa.Column("blood_type", sa.String(2), nullable=True),
        sa.Column("medication_carried", sa.String(200), nullable=True),
        sa.Column("routine_medication", sa.String(200), nullable=True),
        sa.Column("doctor", sa.String(150), nullable=True),
        sa.Column("insurance", sa.String(100), nullable=True),
        sa.Column("coach_message", sa.String(500), nullable=True),
        sa.Column("health_updated_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("health_updated_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"),
                   nullable=True),
        sa.Column("shoe", sa.String(100), nullable=True),
        sa.Column("helmet", sa.String(60), nullable=True),
        sa.Column("protector", sa.String(100), nullable=True),
        sa.Column("jersey", sa.String(30), nullable=True),
        sa.Column("gear_updated_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("gear_updated_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"),
                   nullable=True),
    )

    op.create_table(
        "athlete_contacts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("athlete_id", sa.Uuid(as_uuid=True), sa.ForeignKey("athletes.id", ondelete="CASCADE"),
                   nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("relation", sa.String(30), nullable=False),
        sa.Column("phone", sa.String(20), nullable=False),
        sa.Column("can_pickup", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("emergency_order", sa.SmallInteger(), nullable=True),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("emergency_order IS NULL OR emergency_order IN (1, 2)", name="ck_athlete_contacts_order"),
        sa.UniqueConstraint("athlete_id", "emergency_order", name="uq_athlete_contacts_emergency_order"),
    )
    op.create_index("ix_athlete_contacts_athlete_id", "athlete_contacts", ["athlete_id"])

    op.create_table(
        "athlete_injuries",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("athlete_id", sa.Uuid(as_uuid=True), sa.ForeignKey("athletes.id", ondelete="CASCADE"),
                   nullable=False),
        sa.Column("occurred_on", sa.Date(), nullable=False),
        sa.Column("what", sa.String(150), nullable=False),
        sa.Column("care", sa.Text(), nullable=True),
        sa.Column("source", sa.String(10), nullable=False, server_default="parent"),
        sa.Column("status", sa.String(15), nullable=False, server_default="waiting"),
        sa.Column("reported_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"),
                   nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_athlete_injuries_athlete_id", "athlete_injuries", ["athlete_id"])

    # external_race is 13 letters; the existing column (String(10)) is too
    # narrow for the new consent kinds this stage adds.
    op.alter_column("registration_consents", "kind", existing_type=sa.String(10), type_=sa.String(13))

    # Data migration: an athlete whose emergency contact is not the account
    # holder becomes one athlete_contacts row (contract §Backend Model).
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, emergency_name, emergency_phone FROM athletes "
            "WHERE emergency_same_as_account = false "
            "AND emergency_name IS NOT NULL AND emergency_name != '' "
            "AND emergency_phone IS NOT NULL AND emergency_phone != ''"
        )
    ).fetchall()
    contacts_table = sa.table(
        "athlete_contacts",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("athlete_id", sa.Uuid(as_uuid=True)),
        sa.column("name", sa.String()),
        sa.column("relation", sa.String()),
        sa.column("phone", sa.String()),
        sa.column("can_pickup", sa.Boolean()),
        sa.column("emergency_order", sa.SmallInteger()),
    )
    if rows:
        import uuid

        op.bulk_insert(
            contacts_table,
            [
                {
                    "id": uuid.uuid4(),
                    "athlete_id": r.id,
                    "name": r.emergency_name,
                    "relation": "Kontak darurat",
                    "phone": r.emergency_phone,
                    "can_pickup": False,
                    "emergency_order": 1,
                }
                for r in rows
            ],
        )


def downgrade() -> None:
    # Consents given under the new kinds this migration added cannot survive
    # shrinking the column back; they are discarded (contract: reversible,
    # athlete_contacts data may be discarded too — these rows are the same spirit).
    op.execute(
        f"DELETE FROM registration_consents WHERE kind IN "
        f"({', '.join(repr(k) for k in _NEW_CONSENT_KINDS)})"
    )
    op.alter_column("registration_consents", "kind", existing_type=sa.String(13), type_=sa.String(10))

    op.drop_index("ix_athlete_injuries_athlete_id", table_name="athlete_injuries")
    op.drop_table("athlete_injuries")
    op.drop_index("ix_athlete_contacts_athlete_id", table_name="athlete_contacts")
    op.drop_table("athlete_contacts")
    op.drop_table("athlete_profiles")
