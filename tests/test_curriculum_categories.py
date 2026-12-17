"""Curriculum categories (PRD F-13a, phase A1).

The rules that matter: the five owner-approved categories exist on a fresh
install, the tree never grows past two levels, a category is switched off
rather than deleted once it has children, and only curriculum managers may
change anything.
"""
import uuid

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.core.seed import (
    SEED_MENUS,
    SEED_PERMISSIONS,
    seed_permissions,
    seed_role_permissions,
    seed_roles,
)
from app.models.curriculum import CurriculumCategory
from app.models.rbac import Permission, Role, RolePermission

PASSWORD = "Str0ng@Pass1"
PREFIX = "/api/v1/curriculum/categories"
MANAGE = ["curriculum.read", "curriculum.create", "curriculum.update", "curriculum.delete"]


async def _actor(async_client, test_db, create_test_user, create_role, assign_role, slugs):
    await seed_permissions(test_db)
    await seed_roles(test_db)
    role = await create_role(f"cur-{uuid.uuid4().hex[:8]}")
    for slug in slugs:
        perm = (
            await test_db.execute(select(Permission).where(Permission.slug == slug))
        ).scalar_one()
        test_db.add(RolePermission(role_id=role.id, permission_id=perm.id))
    await test_db.commit()

    email = f"cur-{uuid.uuid4().hex[:8]}@example.com"
    user = await create_test_user(email=email, password=PASSWORD)
    await assign_role(user, role)
    res = await async_client.post(
        "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
    )
    assert res.status_code == 200, res.text
    return {
        "Authorization": f"Bearer {res.json()['data']['access_token']}",
        "X-CSRF-Token": res.cookies.get("csrf_token", ""),
    }


@pytest.fixture
def manager(async_client, test_db, create_test_user, create_role, assign_role):
    async def _make(slugs=MANAGE):
        return await _actor(async_client, test_db, create_test_user, create_role, assign_role, slugs)
    return _make


async def _seeded(test_db):
    from app.core.curriculum_seed import seed_curriculum_categories

    await seed_curriculum_categories(test_db)
    rows = (await test_db.execute(select(CurriculumCategory))).scalars().all()
    return {r.code: r for r in rows}


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_creates_the_five_categories_and_their_subcategories(test_db):
    rows = await _seeded(test_db)
    top = {c for c, r in rows.items() if r.parent_id is None}
    order = sorted((r for r in rows.values() if r.parent_id is None), key=lambda r: r.order_index)
    assert [r.code for r in order][:5] == [
        "pemanasan-pendinginan-pemulihan", "teknik", "trik", "fisik", "tambahan-pengayaan",
    ]
    assert {"teknik", "trik", "fisik", "pemanasan-pendinginan-pemulihan", "tambahan-pengayaan"} <= top

    def children(code):
        return {r.name for r in rows.values() if r.parent_id == rows[code].id}

    # Subcategories follow the club's curriculum workbook (Detail Materi).
    assert len(children("teknik")) == 8
    assert len(children("trik")) == 6
    assert len(children("fisik")) == 12
    assert len(children("pemanasan-pendinginan-pemulihan")) == 5
    assert len(children("tambahan-pengayaan")) == 3
    assert "Jatuh & bangun aman" in children("teknik")
    assert "Freestyle Slide" in children("trik")
    assert {"Raise", "Activate & Mobilise", "Potentiate"} <= children("pemanasan-pendinginan-pemulihan")


@pytest.mark.asyncio
async def test_seed_defaults_follow_the_prd(test_db):
    rows = await _seeded(test_db)
    by_name = {r.name: r for r in rows.values() if r.parent_id is not None}

    # Every subcategory inherits its category's defaults.
    assert by_name["Pengereman"].default_measurement == "rubric"
    assert by_name["Pengereman"].default_required is True
    assert by_name["Spinning"].default_measurement == "rubric_count"
    assert by_name["Daya ledak"].default_measurement == "numeric"
    assert (by_name["Raise"].default_measurement, by_name["Raise"].default_required) == ("none", False)
    assert by_name["Yoga"].default_required is False


@pytest.mark.asyncio
async def test_seed_is_idempotent(test_db):
    first = len(await _seeded(test_db))
    second = len(await _seeded(test_db))
    assert first == second == 39


@pytest.mark.asyncio
async def test_seed_never_resurrects_a_deleted_subcategory(test_db):
    """The data is a starting point the club then owns: once anything exists,
    the boot-time seed must leave the table alone."""
    rows = await _seeded(test_db)
    gone = rows["tambahan-pengayaan-hiking"]
    snapshot = {c.key: getattr(gone, c.key) for c in CurriculumCategory.__table__.columns}
    await test_db.execute(delete(CurriculumCategory).where(CurriculumCategory.id == gone.id))
    await test_db.commit()
    try:
        again = await _seeded(test_db)
        assert "tambahan-pengayaan-hiking" not in again
    finally:
        # The test database is shared; put the row back for the other tests.
        test_db.add(CurriculumCategory(**snapshot))
        await test_db.commit()


# ---------------------------------------------------------------------------
# Permissions, roles, menu
# ---------------------------------------------------------------------------


def test_curriculum_permissions_are_catalogued():
    slugs = {p["slug"] for p in SEED_PERMISSIONS}
    assert set(MANAGE) <= slugs


@pytest.mark.asyncio
async def test_head_coach_manages_and_coach_only_reads(test_db):
    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)

    async def granted(role_slug):
        role = (await test_db.execute(select(Role).where(Role.slug == role_slug))).scalar_one()
        rows = await test_db.execute(
            select(Permission.slug)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .where(RolePermission.role_id == role.id)
        )
        return set(rows.scalars().all())

    head = await granted("head-coach")
    coach = await granted("coach")
    assert set(MANAGE) <= head
    assert "curriculum.read" in coach
    assert not ({"curriculum.create", "curriculum.update", "curriculum.delete"} & coach)
    # Neither role is an administrator.
    assert "users.read" not in head and "roles.update" not in head


def test_curriculum_has_no_menu_of_its_own():
    """The curriculum lives inside Kelola pelatihan (/training)."""
    by_path = {m["path"]: m for m in SEED_MENUS}
    assert "/curriculum" not in by_path
    assert by_path["/training"]["required_permission"] == "training.read"
    orders = [m["order_index"] for m in SEED_MENUS if m["parent"] is None]
    assert len(orders) == len(set(orders)), "top-level menu order must not tie"


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tree_lists_categories_with_their_subcategories(async_client, test_db, manager):
    await _seeded(test_db)
    headers = await manager(["curriculum.read"])

    res = await async_client.get(PREFIX, headers=headers)
    assert res.status_code == 200, res.text
    tree = res.json()["data"]
    teknik = next(n for n in tree if n["code"] == "teknik")
    assert len(teknik["children"]) == 8
    names = [c["name"] for c in teknik["children"]]
    assert names.index("Posisi & keseimbangan") < names.index("Lintasan & rombongan")


@pytest.mark.asyncio
async def test_reading_requires_permission(async_client, test_db, manager):
    headers = await manager(["dashboard.read"])
    res = await async_client.get(PREFIX, headers=headers)
    assert res.status_code == 403


@pytest.mark.asyncio
async def test_reader_cannot_change_anything(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager(["curriculum.read"])

    assert (await async_client.post(PREFIX, json={"name": "X"}, headers=headers)).status_code == 403
    cid = str(rows["trik"].id)
    assert (await async_client.patch(f"{PREFIX}/{cid}", json={"name": "Y"}, headers=headers)).status_code == 403
    assert (await async_client.delete(f"{PREFIX}/{cid}", headers=headers)).status_code == 403


@pytest.mark.asyncio
async def test_new_subcategory_inherits_its_category_defaults(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()

    res = await async_client.post(
        PREFIX,
        json={"name": f"Rintangan {uuid.uuid4().hex[:4]}", "parent_id": str(rows["fisik"].id)},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["default_measurement"] == "numeric"
    assert data["default_required"] is True
    assert data["color"] == rows["fisik"].color


@pytest.mark.asyncio
async def test_tree_never_grows_past_two_levels(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    sub = rows["teknik-pengereman"]

    res = await async_client.post(
        PREFIX, json={"name": "Terlalu dalam", "parent_id": str(sub.id)}, headers=headers
    )
    assert res.status_code == 422, res.text

    # Moving a category that holds subcategories under another one would
    # create a third level just as surely.
    res = await async_client.patch(
        f"{PREFIX}/{rows['trik'].id}", json={"parent_id": str(rows["teknik"].id)}, headers=headers
    )
    assert res.status_code == 422, res.text

    res = await async_client.patch(
        f"{PREFIX}/{sub.id}", json={"parent_id": str(sub.id)}, headers=headers
    )
    assert res.status_code == 422, res.text


@pytest.mark.asyncio
async def test_subcategory_can_move_to_another_category(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    res = await async_client.post(
        PREFIX, json={"name": f"Pindah {uuid.uuid4().hex[:4]}", "parent_id": str(rows["trik"].id)},
        headers=headers,
    )
    sid = res.json()["data"]["id"]

    res = await async_client.patch(
        f"{PREFIX}/{sid}", json={"parent_id": str(rows["fisik"].id)}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["parent_id"] == str(rows["fisik"].id)


@pytest.mark.asyncio
async def test_invalid_measurement_is_rejected(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    res = await async_client.patch(
        f"{PREFIX}/{rows['teknik-start-akselerasi'].id}", json={"default_measurement": "stopwatch"}, headers=headers
    )
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_code_cannot_be_changed(test_db):
    """Update has no `code` field; the service must refuse even if one is
    forced in, or the guard only exists by accident of the schema."""
    from app.api.v1.curriculum import service
    from app.schemas.curriculum import UpdateCurriculumCategoryRequest

    rows = await _seeded(test_db)
    payload = UpdateCurriculumCategoryRequest(name="Trik Baru")
    object.__setattr__(payload, "code", "something-else")
    payload.model_fields_set.add("code")
    await service.update_category(test_db, rows["trik"].id, payload)
    refreshed = (
        await test_db.execute(select(CurriculumCategory).where(CurriculumCategory.id == rows["trik"].id))
    ).scalar_one()
    assert refreshed.code == "trik"
    refreshed.name = "Trik"
    await test_db.commit()


@pytest.mark.asyncio
async def test_category_with_subcategories_cannot_be_deleted(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    res = await async_client.delete(f"{PREFIX}/{rows['fisik'].id}", headers=headers)
    assert res.status_code == 409
    assert "nonaktif" in res.json()["error"]["message"].lower()


@pytest.mark.asyncio
async def test_empty_subcategory_can_be_deleted(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    res = await async_client.post(
        PREFIX, json={"name": f"Hapus {uuid.uuid4().hex[:4]}", "parent_id": str(rows["trik"].id)},
        headers=headers,
    )
    sid = res.json()["data"]["id"]
    res = await async_client.delete(f"{PREFIX}/{sid}", headers=headers)
    assert res.status_code == 200, res.text
    count = (
        await test_db.execute(
            select(func.count(CurriculumCategory.id)).where(CurriculumCategory.id == uuid.UUID(sid))
        )
    ).scalar_one()
    assert count == 0


@pytest.mark.asyncio
async def test_active_only_hides_inactive_rows_and_their_children(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    res = await async_client.patch(
        f"{PREFIX}/{rows['tambahan-pengayaan'].id}", json={"is_active": False}, headers=headers
    )
    assert res.status_code == 200, res.text
    try:
        res = await async_client.get(f"{PREFIX}?active_only=true", headers=headers)
        codes = {n["code"] for n in res.json()["data"]}
        assert "tambahan-pengayaan" not in codes

        # The management view keeps it, or it could never be switched back on.
        res = await async_client.get(PREFIX, headers=headers)
        node = next(n for n in res.json()["data"] if n["code"] == "tambahan-pengayaan")
        assert node["is_active"] is False and len(node["children"]) == 3
    finally:
        await async_client.patch(
            f"{PREFIX}/{rows['tambahan-pengayaan'].id}", json={"is_active": True}, headers=headers
        )


@pytest.mark.asyncio
async def test_active_only_hides_an_inactive_subcategory(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    sub = rows["trik-freestyle-slide"]
    res = await async_client.patch(f"{PREFIX}/{sub.id}", json={"is_active": False}, headers=headers)
    assert res.status_code == 200, res.text
    try:
        res = await async_client.get(f"{PREFIX}?active_only=true", headers=headers)
        trik = next(n for n in res.json()["data"] if n["code"] == "trik")
        assert "trik-freestyle-slide" not in {c["code"] for c in trik["children"]}
    finally:
        await async_client.patch(f"{PREFIX}/{sub.id}", json={"is_active": True}, headers=headers)


@pytest.mark.asyncio
async def test_duplicate_name_in_the_same_category_is_refused(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    res = await async_client.post(
        PREFIX, json={"name": "Pengereman", "parent_id": str(rows["teknik"].id)}, headers=headers
    )
    assert res.status_code == 409, res.text


@pytest.mark.asyncio
async def test_names_are_unique_per_level_ignoring_case(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()

    # Top level, on create and on rename.
    res = await async_client.post(PREFIX, json={"name": "fisik"}, headers=headers)
    assert res.status_code == 409, res.text
    res = await async_client.patch(f"{PREFIX}/{rows['trik'].id}", json={"name": "FISIK"}, headers=headers)
    assert res.status_code == 409, res.text

    # Inside a category, regardless of case.
    res = await async_client.post(
        PREFIX, json={"name": "pengereman", "parent_id": str(rows["teknik"].id)}, headers=headers
    )
    assert res.status_code == 409, res.text

    # Moving a subcategory next to one with the same name.
    res = await async_client.post(
        PREFIX, json={"name": "Daya ledak", "parent_id": str(rows["trik"].id)}, headers=headers
    )
    assert res.status_code == 201, res.text
    sid = res.json()["data"]["id"]
    try:
        res = await async_client.patch(
            f"{PREFIX}/{sid}", json={"parent_id": str(rows["fisik"].id)}, headers=headers
        )
        assert res.status_code == 409, res.text
    finally:
        await async_client.delete(f"{PREFIX}/{sid}", headers=headers)

    # Renaming a row to its own name (another field changing) is not a clash.
    res = await async_client.patch(
        f"{PREFIX}/{rows['trik'].id}", json={"name": "Trik", "color": "#7c3aed"}, headers=headers
    )
    assert res.status_code == 200, res.text


@pytest.mark.asyncio
async def test_database_refuses_a_duplicate_top_level_name(test_db):
    """The service check can be raced; the index is what actually holds."""
    await _seeded(test_db)
    test_db.add(CurriculumCategory(code=f"dup-{uuid.uuid4().hex[:6]}", name="TEKNIK"))
    with pytest.raises(IntegrityError):
        await test_db.commit()
    await test_db.rollback()


@pytest.mark.asyncio
async def test_negative_order_is_rejected(async_client, test_db, manager):
    rows = await _seeded(test_db)
    headers = await manager()
    res = await async_client.patch(f"{PREFIX}/{rows['trik'].id}", json={"order_index": -1}, headers=headers)
    assert res.status_code == 422
