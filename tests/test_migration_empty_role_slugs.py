"""The empty-slug cleanup for #121, run against a real table.

Before #118 a symbol-only name ("!!!") was stored with slug "". The unique
constraint allows at most one such row; this gives it a slug derived from
its id, so it is unique and stable.
"""
import importlib.util
import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
MIGRATION = next(VERSIONS.glob("*_fill_empty_role_slugs.py"))
BROKEN = uuid.UUID("12345678-1234-5678-1234-567812345678")
FINE = uuid.UUID("87654321-4321-8765-4321-876543218765")


def _load():
    spec = importlib.util.spec_from_file_location("m121", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(step, rows):
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE roles (id TEXT PRIMARY KEY, slug TEXT UNIQUE)"))
        for rid, slug in rows:
            conn.execute(sa.text("INSERT INTO roles VALUES (:i, :s)"), {"i": str(rid), "s": slug})
        with Operations.context(MigrationContext.configure(conn)):
            step(_load())
        return dict(conn.execute(sa.text("SELECT id, slug FROM roles")).all())


def test_upgrade_gives_the_empty_slug_a_unique_one():
    out = _run(lambda m: m.upgrade(), [(BROKEN, ""), (FINE, "editor")])
    assert out[str(FINE)] == "editor"
    assert out[str(BROKEN)] == "role-" + BROKEN.hex
    assert "" not in out.values()


def test_upgrade_is_a_no_op_without_empty_slugs():
    rows = [(FINE, "editor")]
    assert _run(lambda m: m.upgrade(), rows) == {str(FINE): "editor"}


def test_upgrade_handles_ids_stored_without_hyphens():
    """SQLAlchemy's Uuid type stores 32 hex chars on SQLite, no hyphens."""
    out = _run(lambda m: m.upgrade(), [(BROKEN.hex, "")])
    assert out[BROKEN.hex] == "role-" + BROKEN.hex


def test_downgrade_leaves_the_data_alone():
    rows = [(BROKEN, "role-" + BROKEN.hex)]
    assert _run(lambda m: m.downgrade(), rows) == {str(BROKEN): "role-" + BROKEN.hex}


def test_the_migration_follows_the_current_head():
    assert _load().down_revision == "a1c2e3d4f5b6"


def test_upgrade_does_not_fail_when_the_generated_slug_is_taken():
    """#121 review: a user can name a role so its slug is "role-<that id>".
    The UPDATE then hit the unique constraint and aborted the whole
    migration, leaving the deploy stuck. The migration picks a free slug."""
    taken = "role-" + BROKEN.hex
    out = _run(lambda m: m.upgrade(), [(BROKEN, ""), (FINE, taken)])
    assert out[str(FINE)] == taken  # the user's role is untouched
    fixed = out[str(BROKEN)]
    assert fixed and fixed != taken and fixed.startswith(taken)
    assert len(set(out.values())) == len(out)
