"""Role names must fit their columns (#109).

SQLite ignores VARCHAR length, so a 150-character name passed every test
while PostgreSQL raised StringDataRightTruncation and answered 500. These
assert what would reach the column, plus the request contract.
"""
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.api.v1.roles import service
from app.models.rbac import Role
from app.schemas.role import CreateRoleRequest, UpdateRoleRequest
from tests.test_role_duplicate import _admin_headers

NAME_MAX = Role.__table__.c.name.type.length
SLUG_MAX = Role.__table__.c.slug.type.length


def test_create_rejects_a_name_longer_than_the_column():
    with pytest.raises(ValidationError):
        CreateRoleRequest(name="r" * (NAME_MAX + 1))
    assert CreateRoleRequest(name="r" * NAME_MAX).name


def test_update_rejects_a_name_longer_than_the_column():
    with pytest.raises(ValidationError):
        UpdateRoleRequest(name="r" * (NAME_MAX + 1))


def test_create_rejects_an_empty_name():
    """An empty name slugifies to "" and would collide on the unique slug."""
    with pytest.raises(ValidationError):
        CreateRoleRequest(name="")


@pytest.mark.asyncio
async def test_slug_from_a_name_at_the_limit_fits_and_has_no_trailing_hyphen(test_db):
    # Character 100 is a space: a naive cut would leave "...-".
    name = "a" * 99 + " b"
    role = await service.create_role(test_db, name=name[:NAME_MAX])
    assert len(role.slug) <= SLUG_MAX
    assert not role.slug.endswith("-")


@pytest.mark.asyncio
async def test_update_and_duplicate_keep_the_slug_within_the_column(test_db):
    role = await service.create_role(test_db, name="Short")
    updated = await service.update_role(test_db, role.id, name="u" * NAME_MAX)
    assert len(updated.slug) <= SLUG_MAX

    copy = await service.duplicate_role(test_db, role.id, name="d" * NAME_MAX)
    assert len(copy.slug) <= SLUG_MAX


@pytest.mark.asyncio
async def test_overlong_names_are_422_on_every_write_endpoint(
    async_client, test_db, create_test_user, assign_role
):
    headers, super_admin = await _admin_headers(
        async_client, test_db, create_test_user, assign_role, "role-len@example.com"
    )
    too_long = "x" * (NAME_MAX + 1)

    created = await async_client.post(
        "/api/v1/roles/", json={"name": too_long}, headers=headers
    )
    assert created.status_code == 422, created.text

    ok = await async_client.post(
        "/api/v1/roles/", json={"name": "Length Probe"}, headers=headers
    )
    role_id = ok.json()["data"]["id"]
    updated = await async_client.put(
        f"/api/v1/roles/{role_id}", json={"name": too_long}, headers=headers
    )
    assert updated.status_code == 422, updated.text

    duplicated = await async_client.post(
        f"/api/v1/roles/{super_admin.id}/duplicate", json={"name": too_long},
        headers=headers,
    )
    assert duplicated.status_code == 422, duplicated.text

    # Nothing half-written was left behind by the refused requests.
    names = (await test_db.execute(select(Role.name))).scalars().all()
    assert too_long not in names


@pytest.mark.asyncio
async def test_a_name_that_grows_when_lowercased_still_fits_the_slug(test_db):
    """#109 review: "İ".lower() is two code points ("i" + U+0307), so a
    100-character name became a 199-character slug. Bounding the name is not
    enough; the slug itself is bounded."""
    name = "\u0130" * NAME_MAX
    assert len(name.lower()) > NAME_MAX  # the premise: lower() can grow

    role = await service.create_role(test_db, name=name)
    assert len(role.slug) <= SLUG_MAX
    assert not role.slug.endswith("-")

    copy = await service.duplicate_role(test_db, role.id, name="x" + "\u0130" * (NAME_MAX - 1))
    assert len(copy.slug) <= SLUG_MAX


# ---------------------------------------------------------------------------
# #118 part 1: a name that slugifies to nothing ("!!!") produced slug "" and
# then a misleading "already exists" 409 for every other symbol-only name.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["!!!", "   ", "@#$%", "\u4e2d\u6587"])
async def test_a_name_without_letters_or_digits_is_refused_clearly(test_db, name):
    from app.core.exceptions import AppException

    with pytest.raises(AppException) as exc:
        await service.create_role(test_db, name=name)
    assert exc.value.status_code == 400
    assert "sudah ada" not in exc.value.message
    slugs = (await test_db.execute(select(Role.slug))).scalars().all()
    assert "" not in slugs


@pytest.mark.asyncio
async def test_update_and_duplicate_refuse_a_name_without_letters_or_digits(test_db):
    from app.core.exceptions import AppException

    role = await service.create_role(test_db, name="Has Letters")
    for call in (
        lambda: service.update_role(test_db, role.id, name="!!!"),
        lambda: service.duplicate_role(test_db, role.id, name="!!!"),
    ):
        with pytest.raises(AppException) as exc:
            await call()
        assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# #118 part 2: the slug check is a SELECT before the write; a concurrent
# request can win in between, and the unique constraint then raised a raw
# IntegrityError (500). Simulated by landing a rival role after the check.
# ---------------------------------------------------------------------------


async def _lose_slug_race(test_db, monkeypatch, slug):
    import uuid as _uuid

    real_execute = test_db.execute
    state = {"done": False}

    async def execute(stmt, *a, **kw):
        result = await real_execute(stmt, *a, **kw)
        sql = str(stmt)
        if not state["done"] and "SELECT" in sql.upper() and "roles.slug = " in sql:
            state["done"] = True
            test_db.add(Role(id=_uuid.uuid4(), name="Rival", slug=slug,
                             is_system=False, is_active=True))
            await test_db.flush()

            class _Empty:
                def scalar_one_or_none(self):
                    return None

            return _Empty()
        return result

    monkeypatch.setattr(test_db, "execute", execute)


@pytest.mark.asyncio
async def test_create_role_race_is_a_409(test_db, monkeypatch):
    from app.core.exceptions import AppException

    await _lose_slug_race(test_db, monkeypatch, "raced-role")
    with pytest.raises(AppException) as exc:
        await service.create_role(test_db, name="Raced Role")
    assert exc.value.status_code == 409
    assert "sudah ada" in exc.value.message


@pytest.mark.asyncio
async def test_update_and_duplicate_role_races_are_409(test_db, monkeypatch):
    from app.core.exceptions import AppException

    role = await service.create_role(test_db, name="Original")
    # Taken now: the rollback after a lost race expires the instance, the way
    # the router only ever passes the id from the path.
    role_id = role.id
    await _lose_slug_race(test_db, monkeypatch, "renamed-role")
    with pytest.raises(AppException) as exc:
        await service.update_role(test_db, role_id, name="Renamed Role")
    assert exc.value.status_code == 409
    monkeypatch.undo()

    await _lose_slug_race(test_db, monkeypatch, "copied-role")
    with pytest.raises(AppException) as exc:
        await service.duplicate_role(test_db, role_id, name="Copied Role")
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_a_lost_role_race_is_logged(test_db, monkeypatch, caplog):
    """The client gets a clean 409; the server keeps the original error."""
    from app.core.exceptions import AppException

    caplog.set_level("WARNING")
    await _lose_slug_race(test_db, monkeypatch, "logged-role-race")
    with pytest.raises(AppException):
        await service.create_role(test_db, name="Logged Role Race")
    assert any(r.exc_info for r in caplog.records if r.levelname == "WARNING")


@pytest.mark.asyncio
async def test_after_a_lost_role_race_the_session_still_works(test_db, monkeypatch):
    await _lose_slug_race(test_db, monkeypatch, "race-then-ok")
    from app.core.exceptions import AppException

    with pytest.raises(AppException):
        await service.create_role(test_db, name="Race Then Ok")
    monkeypatch.undo()
    ok = await service.create_role(test_db, name="After The Race")
    assert ok.slug == "after-the-race"


@pytest.mark.asyncio
async def test_permission_deleted_mid_duplicate_is_not_called_a_duplicate_name(test_db, monkeypatch):
    """#118 review: duplicate_role's last commit inserts the copied grants.
    A permission deleted in between fails that INSERT on its foreign key; the
    name is free, so "Role dengan nama ini sudah ada" would send the admin
    off renaming for nothing."""
    import uuid as _uuid

    from sqlalchemy import text

    from app.core.exceptions import AppException
    from app.models.rbac import Permission, RolePermission

    perm = Permission(id=_uuid.uuid4(), name="Probe", slug=f"probe.{_uuid.uuid4().hex[:6]}",
                      module="probe", action="read")
    source = await service.create_role(test_db, name="Source With Grant")
    test_db.add(perm)
    await test_db.flush()
    test_db.add(RolePermission(role_id=source.id, permission_id=perm.id))
    await test_db.commit()
    source_id, perm_id = source.id, perm.id

    real_execute = test_db.execute
    state = {"done": False}

    async def execute(stmt, *a, **kw):
        result = await real_execute(stmt, *a, **kw)
        if not state["done"] and "role_permissions.permission_id" in str(stmt):
            state["done"] = True
            # Someone deletes the permission after its id was read.
            await real_execute(text("PRAGMA foreign_keys=OFF"))
            await real_execute(text("DELETE FROM permissions WHERE id = :id"), {"id": perm_id.hex})
            await real_execute(text("PRAGMA foreign_keys=ON"))
        return result

    monkeypatch.setattr(test_db, "execute", execute)
    with pytest.raises(AppException) as exc:
        await service.duplicate_role(test_db, source_id, name="Copy Of Source")
    assert exc.value.status_code == 409
    assert "sudah ada" not in exc.value.message
