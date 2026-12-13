"""Shared database helpers."""
import pytest
from sqlalchemy.exc import IntegrityError

from app.core.database import is_unique_violation


class _PgError(Exception):
    pass


@pytest.mark.parametrize(
    "sqlstate, unique",
    [("23505", True), ("23503", False), ("23502", False), ("23514", False)],
)
def test_postgres_sqlstate_decides_unique_vs_other(sqlstate, unique):
    """Production runs psycopg, which reports a SQLSTATE; SQLite in the other
    tests never takes this branch, so it is pinned here."""
    orig = _PgError("violation")
    orig.sqlstate = sqlstate
    assert is_unique_violation(IntegrityError("INSERT ...", {}, orig)) is unique


@pytest.mark.parametrize(
    "message, unique",
    [("UNIQUE constraint failed: roles.slug", True),
     ("FOREIGN KEY constraint failed", False),
     ("NOT NULL constraint failed: roles.name", False)],
)
def test_sqlite_message_decides_unique_vs_other(message, unique):
    assert is_unique_violation(IntegrityError("INSERT ...", {}, Exception(message))) is unique


def test_every_module_uses_the_shared_helper():
    """#121: Category kept a private copy; two copies drift apart."""
    import app.api.v1.categories.service as categories
    import app.api.v1.roles.service as roles

    for module in (categories, roles):
        assert not hasattr(module, "_is_unique_violation"), module.__name__
        assert module.is_unique_violation is is_unique_violation
