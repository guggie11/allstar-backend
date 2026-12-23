"""Kelas + Anggota Tahap 1 (kontrak kelas-anggota.md)

- class_levels: alias (varchar 40), sessions_per_month (smallint). The old
  single head_coach_id is replaced by class_level_coaches(level_id,
  coach_profile_id, position) — a level may have more than one coach
  (decision 2). The existing head coach is copied in as position 1 before
  the column is dropped; downgrade restores it from that same row.
- athletes: coach_profile_id (nullable, SET NULL) — the per-athlete coach
  (decision §Detail panel), validated to be one of the athlete's level's
  coaches by the service layer, never by this migration.
- athlete_member_events: the member history list (decision 3).
- Data migration: athletes.status 'accepted' -> 'active' (decision 1). A
  member is now active the moment Tahap B accepts them; 'accepted' is no
  longer a status this app writes. Downgrading restores 'accepted' for any
  row currently 'active' — rows moved to cuti/nonaktif after the upgrade
  are not (and cannot be) un-migrated back through 'accepted'.

Revision ID: d14bfd8e638d
Revises: 6692c3d6f720
Create Date: 2026-12-23
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d14bfd8e638d"
down_revision: str | None = "6692c3d6f720"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Guard: a head_coach_id with no matching coach_profiles row would be
    # silently dropped by the INSERT...JOIN below. Dev has none of these;
    # prod must not lose a coach assignment without anyone noticing, so
    # this fails loudly and names exactly which levels need a fix first.
    bind = op.get_bind()
    missing = bind.execute(
        sa.text(
            "SELECT cl.id, cl.name FROM class_levels cl "
            "WHERE cl.head_coach_id IS NOT NULL AND NOT EXISTS ("
            "  SELECT 1 FROM coach_profiles cp WHERE cp.user_id = cl.head_coach_id)"
        )
    ).fetchall()
    if missing:
        listed = ", ".join(f"{name!r} ({level_id})" for level_id, name in missing)
        raise RuntimeError(
            "Kelas + Anggota Tahap 1 migration refused: these class_levels "
            f"have a head_coach_id whose user has no coach_profiles row, so "
            f"the coach would be dropped instead of copied into "
            f"class_level_coaches: {listed}. Give that user a coach profile, "
            "or clear head_coach_id on these levels, then run this migration "
            "again."
        )

    # ── Kelas: alias, sesi/bulan, multi-coach ───────────────────────────────
    op.add_column("class_levels", sa.Column("alias", sa.String(40), nullable=True))
    op.add_column("class_levels", sa.Column("sessions_per_month", sa.SmallInteger(), nullable=True))

    op.create_table(
        "class_level_coaches",
        sa.Column(
            "class_level_id", sa.Uuid(), sa.ForeignKey("class_levels.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "coach_profile_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("position", sa.SmallInteger(), nullable=False),
    )
    op.create_index(
        "ix_class_level_coaches_coach_profile_id", "class_level_coaches", ["coach_profile_id"]
    )

    # Every class level that had a head coach keeps it, now as position 1.
    op.execute(
        "INSERT INTO class_level_coaches (class_level_id, coach_profile_id, position) "
        "SELECT cl.id, cp.id, 1 FROM class_levels cl "
        "JOIN coach_profiles cp ON cp.user_id = cl.head_coach_id "
        "WHERE cl.head_coach_id IS NOT NULL"
    )
    op.drop_column("class_levels", "head_coach_id")

    # ── Anggota: coach per atlet, riwayat ────────────────────────────────────
    op.add_column(
        "athletes",
        sa.Column(
            "coach_profile_id", sa.Uuid(), sa.ForeignKey("coach_profiles.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_athletes_coach_profile_id", "athletes", ["coach_profile_id"])

    op.create_table(
        "athlete_member_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "athlete_id", sa.Uuid(), sa.ForeignKey("athletes.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("from_value", sa.String(100), nullable=True),
        sa.Column("to_value", sa.String(100), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_athlete_member_events_athlete_id", "athlete_member_events", ["athlete_id"])

    # ── Data migration: accepted -> active (decision 1) ─────────────────────
    op.execute("UPDATE athletes SET status = 'active' WHERE status = 'accepted'")


def downgrade() -> None:
    op.execute("UPDATE athletes SET status = 'accepted' WHERE status = 'active'")

    op.drop_index("ix_athlete_member_events_athlete_id", table_name="athlete_member_events")
    op.drop_table("athlete_member_events")

    op.drop_index("ix_athletes_coach_profile_id", table_name="athletes")
    op.drop_column("athletes", "coach_profile_id")

    op.add_column(
        "class_levels",
        sa.Column("head_coach_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.execute(
        "UPDATE class_levels SET head_coach_id = ("
        "  SELECT cp.user_id FROM class_level_coaches clc "
        "  JOIN coach_profiles cp ON cp.id = clc.coach_profile_id "
        "  WHERE clc.class_level_id = class_levels.id AND clc.position = 1"
        ")"
    )

    op.drop_index("ix_class_level_coaches_coach_profile_id", table_name="class_level_coaches")
    op.drop_table("class_level_coaches")

    op.drop_column("class_levels", "sessions_per_month")
    op.drop_column("class_levels", "alias")
