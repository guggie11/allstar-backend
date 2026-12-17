"""Regression: create_menu must return a fully serialisable menu.

Mirrors the MissingGreenlet class already fixed for update/order/roles.
"""
import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.menus import service
from app.api.v1.menus.router import menu_to_response
from app.models.base import Base
from app.models.rbac import Role


@pytest.fixture
async def test_db(fake_redis, monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(service, "redis_client", fake_redis)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        yield db
    await engine.dispose()


async def test_create_menu_with_roles_is_serialisable(test_db):
    role = Role(id=uuid.uuid4(), name="Editor", slug="editor")
    test_db.add(role)
    await test_db.commit()
    test_db.expunge_all()  # Do not let the identity map mask a missing load.

    menu = await service.create_menu(
        test_db,
        label="Reports",
        icon="chart",
        path="/reports",
        parent_id=None,
        order_index=0,
        is_active=True,
        role_ids=[role.id],
    )

    response = menu_to_response(menu)
    assert response.label == "Reports"
    assert [r.slug for r in response.roles] == ["editor"]


async def test_a_second_menu_for_the_same_page_is_refused(test_db):
    from app.core.exceptions import AppException

    kw = dict(icon=None, parent_id=None, order_index=0, is_active=True, role_ids=[])
    first = await service.create_menu(test_db, label="A", path="/same", **kw)
    with pytest.raises(AppException) as err:
        await service.create_menu(test_db, label="B", path="/same", **kw)
    assert err.value.status_code == 409
    other = await service.create_menu(test_db, label="C", path="/other", **kw)
    with pytest.raises(AppException):
        await service.update_menu(test_db, other.id, label=None, icon=None, path="/same",
                                  parent_id=None, order_index=None, is_active=None, role_ids=None)
    # Saving a menu with its own path is fine.
    await service.update_menu(test_db, first.id, label="A2", icon=None, path="/same",
                              parent_id=None, order_index=None, is_active=None, role_ids=None)


async def test_a_path_taken_meanwhile_is_a_409_not_a_500(test_db, monkeypatch):
    """Two admins at once: both pass the check, the unique index stops one."""
    from app.core.exceptions import AppException

    kw = dict(icon=None, parent_id=None, order_index=0, is_active=True, role_ids=[])
    await service.create_menu(test_db, label="A", path="/same", **kw)
    other_id = (await service.create_menu(test_db, label="C", path="/other", **kw)).id  # rollback expires rows

    async def passes(*_args, **_kwargs):
        return None

    monkeypatch.setattr(service, "_assert_path_free", passes)
    with pytest.raises(AppException) as err:
        await service.create_menu(test_db, label="B", path="/same", **kw)
    assert (err.value.status_code, err.value.code) == (409, "MENUS_PATH_TAKEN")
    with pytest.raises(AppException) as err:
        await service.update_menu(test_db, other_id, label=None, icon=None, path="/same",
                                  parent_id=None, order_index=None, is_active=None, role_ids=None)
    assert err.value.status_code == 409
    # The session is usable afterwards.
    await service.create_menu(test_db, label="D", path="/free", **kw)
