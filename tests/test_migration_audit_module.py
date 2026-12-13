"""The data migration for #116, run against a real table.

The app's tests build the schema from the models, so a migration's data
step is never exercised by them; this runs it through Alembic directly.
"""
import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

# Resolved from this file, not the cwd, so pytest runs from any directory.
VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
MIGRATION = next(VERSIONS.glob("*_fix_category_audit_module.py"))


def _load():
    spec = importlib.util.spec_from_file_location("m116", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(step):
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE audit_logs (id INTEGER, module TEXT)"))
        conn.execute(sa.text(
            "INSERT INTO audit_logs VALUES (1, 'categorys'), (2, 'categorys'), "
            "(3, 'category-groups'), (4, 'categories'), (5, 'users')"
        ))
        with Operations.context(MigrationContext.configure(conn)):
            step(_load())
        return dict(conn.execute(sa.text("SELECT id, module FROM audit_logs")).all())


def test_upgrade_renames_only_the_misspelled_rows():
    assert _run(lambda m: m.upgrade()) == {
        1: "categories", 2: "categories",
        3: "category-groups", 4: "categories", 5: "users",
    }


def test_downgrade_leaves_the_data_alone():
    """Old and new rows are indistinguishable after the upgrade, so turning
    them back would also misspell rows that were written correctly."""
    before = _run(lambda m: None)
    assert _run(lambda m: m.downgrade()) == before


def test_the_migration_follows_the_current_head():
    mod = _load()
    assert mod.down_revision == "c8a7b6d5e4f3"
