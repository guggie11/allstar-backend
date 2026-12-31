"""Training reference data (PRD v1.4 F-31, phase P1)."""
import uuid

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.core.seed import SEED_MENUS, seed_permissions, seed_role_permissions, seed_roles
from app.core.training_seed import seed_training
from app.models.coach import CoachProfile
from app.models.rbac import Permission, Role, RolePermission
from app.models.training import (
    ClassLevel,
    Program,
    ProgramSlot,
    TrainingDiscipline,
    TrainingTier,
    Venue,
)

PASSWORD = "Str0ng@Pass1"
API = "/api/v1/training"
ALL = ["training.read", "training.create", "training.update", "training.delete"]


async def _login(async_client, test_db, create_test_user, create_role, assign_role, slugs, role=None):
    await seed_permissions(test_db)
    await seed_roles(test_db)
    if role is None:
        role = await create_role(f"tr-{uuid.uuid4().hex[:8]}")
        for slug in slugs:
            perm = (
                await test_db.execute(select(Permission).where(Permission.slug == slug))
            ).scalar_one()
            test_db.add(RolePermission(role_id=role.id, permission_id=perm.id))
        await test_db.commit()
    email = f"tr-{uuid.uuid4().hex[:8]}@example.com"
    user = await create_test_user(email=email, password=PASSWORD)
    await assign_role(user, role)
    res = await async_client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    headers = {
        "Authorization": f"Bearer {res.json()['data']['access_token']}",
        "X-CSRF-Token": res.cookies.get("csrf_token", ""),
    }
    return headers, user


@pytest.fixture
def actor(async_client, test_db, create_test_user, create_role, assign_role):
    async def _make(slugs=ALL, role=None):
        return await _login(
            async_client, test_db, create_test_user, create_role, assign_role, slugs, role
        )
    return _make


async def _seeded(test_db):
    await seed_training(test_db)

    async def names(model):
        return {r.name: r for r in (await test_db.execute(select(model))).scalars().all()}

    return {
        "disc": await names(TrainingDiscipline),
        "tier": await names(TrainingTier),
        "venue": await names(Venue),
        "level": await names(ClassLevel),
        "program": await names(Program),
    }


def _name(prefix="X"):
    return f"{prefix} {uuid.uuid4().hex[:6]}"


# ── Seed ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_seed_matches_the_owner_decisions(test_db):
    d = await _seeded(test_db)
    assert {"General Inline Skating", "Classic Freestyle Slalom", "Speed Slalom", "Freestyle Slides"} <= set(d["disc"])
    assert {"Pemula", "Menengah", "Mahir"} <= set(d["tier"])
    levels = d["level"]
    assert levels["Swift"].tier_id == d["tier"]["Pemula"].id
    assert levels["Canopus 2"].tier_id == d["tier"]["Menengah"].id
    assert levels["Sirius"].tier_id == d["tier"]["Mahir"].id
    assert {x.name for x in levels["Sirius"].disciplines} == {
        "Classic Freestyle Slalom", "Speed Slalom", "Freestyle Slides",
    }
    weekend = d["program"]["Reguler Weekend"]
    swift = [s for s in weekend.slots if s.class_level_id == levels["Swift"].id]
    assert len(weekend.slots) == 10 and len(swift) == 2
    assert all(s.end_time.hour == 12 for s in swift)
    assert all(s.class_level_id is None for s in d["program"]["Reguler Weekday"].slots)


@pytest.mark.asyncio
async def test_seed_is_idempotent(test_db):
    await seed_training(test_db)
    counts = [
        (await test_db.execute(select(func.count()).select_from(m))).scalar_one()
        for m in (TrainingDiscipline, TrainingTier, Venue, ClassLevel, Program, ProgramSlot)
    ]
    await seed_training(test_db)
    again = [
        (await test_db.execute(select(func.count()).select_from(m))).scalar_one()
        for m in (TrainingDiscipline, TrainingTier, Venue, ClassLevel, Program, ProgramSlot)
    ]
    assert counts == again
    assert counts[:5] == [5, 3, 2, 5, 6]


@pytest.mark.asyncio
async def test_seed_never_resurrects_a_deleted_program(test_db):
    """Seeding runs only on a fresh install (every table empty)."""
    d = await _seeded(test_db)
    gone = d["program"]["Street Rolling"]
    snapshot = {c.key: getattr(gone, c.key) for c in Program.__table__.columns}
    takes = list(gone.levels)
    await test_db.execute(delete(Program).where(Program.id == gone.id))
    await test_db.commit()
    try:
        await seed_training(test_db)
        assert "Street Rolling" not in (await _seeded(test_db))["program"]
    finally:
        test_db.add(Program(**snapshot, levels=takes))
        await test_db.commit()


# ── Permissions and menu ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_only_the_head_coach_gets_training_management(test_db):
    """Kelola pelatihan belongs to the Head Coach; coaches get none of it."""
    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)

    async def granted(slug):
        role = (await test_db.execute(select(Role).where(Role.slug == slug))).scalar_one()
        return {
            p
            for p in (
                await test_db.execute(
                    select(Permission.slug)
                    .join(RolePermission, RolePermission.permission_id == Permission.id)
                    .where(RolePermission.role_id == role.id)
                )
            ).scalars()
            if p.startswith("training.")
        }

    assert await granted("head-coach") == set(ALL)
    assert await granted("coach") == set()


def test_master_data_menu_is_management_only_and_kategori_child_is_gone():
    by_path = {m["path"]: m for m in SEED_MENUS}
    assert by_path["/master-data"]["required_permission"] == "training.read"
    assert "/curriculum/categories" not in by_path
    assert "/curriculum" not in by_path
    orders = [m["order_index"] for m in SEED_MENUS if m["parent"] is None]
    assert len(orders) == len(set(orders))


@pytest.mark.asyncio
async def test_every_endpoint_needs_its_permission(async_client, test_db, actor):
    d = await _seeded(test_db)
    headers, _ = await actor(["dashboard.read"])
    for path in ("disciplines", "tiers", "venues", "class-levels", "programs", "coaches"):
        assert (await async_client.get(f"{API}/{path}", headers=headers)).status_code == 403
    reader, _ = await actor(["training.read"])
    tid = d["tier"]["Pemula"].id
    assert (await async_client.post(f"{API}/tiers", json={"name": "Y"}, headers=reader)).status_code == 403
    assert (await async_client.patch(f"{API}/tiers/{tid}", json={"name": "Y"}, headers=reader)).status_code == 403
    assert (await async_client.delete(f"{API}/tiers/{tid}", headers=reader)).status_code == 403


# ── Shared rules ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("path,taken", [
    ("disciplines", "freestyle slides"),
    ("tiers", "PEMULA"),
    ("venues", "lucky square lt. 5"),
    ("programs", "privat"),
])
async def test_names_are_unique_ignoring_case(async_client, test_db, actor, path, taken):
    await _seeded(test_db)
    headers, _ = await actor()
    res = await async_client.post(f"{API}/{path}", json={"name": taken}, headers=headers)
    assert res.status_code == 409, res.text

    res = await async_client.post(f"{API}/{path}", json={"name": _name()}, headers=headers)
    assert res.status_code == 201, res.text
    rid = res.json()["data"]["id"]
    try:
        res = await async_client.patch(f"{API}/{path}/{rid}", json={"name": taken}, headers=headers)
        assert res.status_code == 409, res.text
    finally:
        await async_client.delete(f"{API}/{path}/{rid}", headers=headers)


@pytest.mark.asyncio
async def test_negative_order_is_rejected(async_client, test_db, actor):
    d = await _seeded(test_db)
    headers, _ = await actor()
    res = await async_client.patch(
        f"{API}/tiers/{d['tier']['Pemula'].id}", json={"order_index": -1}, headers=headers
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["message"] == "Harus lebih besar atau sama dengan 0."
    assert body["error"]["details"] == [
        {"field": "order_index", "message": "Harus lebih besar atau sama dengan 0."}
    ]
    assert "request_id" in body["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path,kind,name", [
    ("tiers", "tier", "Pemula"),
    ("disciplines", "disc", "General Inline Skating"),
    ("venues", "venue", "Lucky Square Lt. 5"),
    ("class-levels", "level", "Swift"),
])
async def test_rows_in_use_are_switched_off_not_deleted(async_client, test_db, actor, path, kind, name):
    d = await _seeded(test_db)
    headers, _ = await actor()
    row = d[kind][name]

    listed = (await async_client.get(f"{API}/{path}", headers=headers)).json()["data"]
    assert next(r for r in listed if r["id"] == str(row.id))["used"] > 0

    res = await async_client.delete(f"{API}/{path}/{row.id}", headers=headers)
    assert res.status_code == 409, res.text
    assert "nonaktif" in res.json()["error"]["message"].lower()

    res = await async_client.patch(f"{API}/{path}/{row.id}", json={"is_active": False}, headers=headers)
    assert res.status_code == 200 and res.json()["data"]["is_active"] is False
    await async_client.patch(f"{API}/{path}/{row.id}", json={"is_active": True}, headers=headers)


@pytest.mark.asyncio
async def test_unused_row_can_be_deleted(async_client, test_db, actor):
    await _seeded(test_db)
    headers, _ = await actor()
    res = await async_client.post(f"{API}/venues", json={"name": _name("Hall")}, headers=headers)
    vid = res.json()["data"]["id"]
    assert (await async_client.delete(f"{API}/venues/{vid}", headers=headers)).status_code == 200
    assert await test_db.get(Venue, uuid.UUID(vid)) is None


# ── Class levels ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_class_level_lists_tier_disciplines_and_usage(async_client, test_db, actor):
    d = await _seeded(test_db)
    headers, _ = await actor()
    rows = (await async_client.get(f"{API}/class-levels", headers=headers)).json()["data"]
    names = [r["name"] for r in rows]
    assert names.index("Swift") < names.index("Canopus 1") < names.index("Sirius")
    sirius = next(r for r in rows if r["name"] == "Sirius")
    assert sirius["tier_id"] == str(d["tier"]["Mahir"].id)
    assert len(sirius["discipline_ids"]) == 3
    # Five programs take it, two weekend slots are reserved for it.
    assert sirius["used"] == 7


@pytest.mark.asyncio
async def test_level_coach_ids_must_be_real_coach_profiles(
    async_client, test_db, actor, create_test_user, assign_role
):
    """coach_ids on a class level (decision 2) are CoachProfile ids: an id
    that is not a coach profile at all is rejected, one that is works."""
    d = await _seeded(test_db)
    headers, outsider = await actor()
    await seed_role_permissions(test_db)
    coach_role = (await test_db.execute(select(Role).where(Role.slug == "coach"))).scalar_one()
    coach = await create_test_user(email=f"coach-{uuid.uuid4().hex[:8]}@example.com", password=PASSWORD)
    await assign_role(coach, coach_role)
    profile = CoachProfile(id=uuid.uuid4(), user_id=coach.id, position="coach", status="active")
    test_db.add(profile)
    await test_db.commit()

    body = {"name": _name("Vega"), "tier_id": str(d["tier"]["Menengah"].id), "coach_ids": [str(outsider.id)]}
    res = await async_client.post(f"{API}/class-levels", json=body, headers=headers)
    assert res.status_code == 422, res.text

    body["coach_ids"] = [str(profile.id)]
    body["discipline_ids"] = [str(d["disc"]["Speed Slalom"].id), str(d["disc"]["Speed Slalom"].id)]
    res = await async_client.post(f"{API}/class-levels", json=body, headers=headers)
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["coaches"] == [{"id": str(profile.id), "name": coach.name}]
    assert data["discipline_ids"] == [str(d["disc"]["Speed Slalom"].id)]

    # The picker hands out coach PROFILE ids, and an id taken from it is
    # accepted by the level form (it used to hand out user ids, so every
    # pick failed with "Ada coach yang tidak ditemukan").
    coaches = (await async_client.get(f"{API}/coaches", headers=headers)).json()["data"]
    assert {"id": str(profile.id), "name": coach.name} in coaches
    assert str(coach.id) not in {c["id"] for c in coaches}
    # Pick by id, not name: other tests also create coaches named "Test User".
    picked = next(c["id"] for c in coaches if c["id"] == str(profile.id))
    res = await async_client.patch(
        f"{API}/class-levels/{data['id']}", json={"coach_ids": [picked]}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["coaches"] == [{"id": str(profile.id), "name": coach.name}]

    # Replace disciplines, clear the coaches.
    res = await async_client.patch(
        f"{API}/class-levels/{data['id']}",
        json={"discipline_ids": [str(d["disc"]["General Inline Skating"].id)], "coach_ids": []},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["discipline_ids"] == [str(d["disc"]["General Inline Skating"].id)]
    assert res.json()["data"]["coaches"] == []
    await async_client.delete(f"{API}/class-levels/{data['id']}", headers=headers)



@pytest.mark.asyncio
async def test_class_level_refuses_unknown_tier(async_client, test_db, actor):
    await _seeded(test_db)
    headers, _ = await actor()
    res = await async_client.post(
        f"{API}/class-levels", json={"name": _name(), "tier_id": str(uuid.uuid4())}, headers=headers
    )
    assert res.status_code == 422


# ── Programs ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_program_slots_are_created_and_replaced(async_client, test_db, actor):
    d = await _seeded(test_db)
    headers, _ = await actor()
    venue = str(d["venue"]["Lucky Square Lt. 5"].id)
    body = {
        "name": _name("Sore"), "kind": "regular",
        "level_ids": [str(d["level"]["Swift"].id)],
        "slots": [
            {"weekday": 2, "start_time": "19:00", "end_time": "21:00", "venue_id": venue},
            {"weekday": 4, "start_time": "16:00", "end_time": "18:00", "venue_id": venue,
             "class_level_id": str(d["level"]["Swift"].id)},
        ],
    }
    res = await async_client.post(f"{API}/programs", json=body, headers=headers)
    assert res.status_code == 201, res.text
    pid = res.json()["data"]["id"]
    assert [s["weekday"] for s in res.json()["data"]["slots"]] == [2, 4]

    res = await async_client.patch(
        f"{API}/programs/{pid}",
        json={"slots": [{"weekday": 5, "start_time": "08:00", "end_time": "10:00"}]},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert [(s["weekday"], s["start_time"]) for s in res.json()["data"]["slots"]] == [(5, "08:00:00")]
    left = (
        await test_db.execute(select(func.count()).where(ProgramSlot.program_id == uuid.UUID(pid)))
    ).scalar_one()
    assert left == 1

    # Renaming alone leaves the slots alone.
    res = await async_client.patch(f"{API}/programs/{pid}", json={"name": _name("Pagi")}, headers=headers)
    assert len(res.json()["data"]["slots"]) == 1
    await async_client.delete(f"{API}/programs/{pid}", headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [
    {"weekday": 1, "start_time": "18:00", "end_time": "16:00"},
    {"weekday": 7, "start_time": "16:00", "end_time": "18:00"},
    {"weekday": 1, "start_time": "16:00", "end_time": "18:00", "venue_id": str(uuid.uuid4())},
    {"weekday": 1, "start_time": "16:00", "end_time": "18:00", "class_level_id": str(uuid.uuid4())},
])
async def test_bad_slots_are_refused(async_client, test_db, actor, slot):
    await _seeded(test_db)
    headers, _ = await actor()
    res = await async_client.post(
        f"{API}/programs", json={"name": _name(), "slots": [slot]}, headers=headers
    )
    assert res.status_code == 422, res.text


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["venue_id", "class_level_id"])
async def test_switched_off_venue_or_level_cannot_be_picked_but_kept(async_client, test_db, actor, ref):
    """A slot must not point at something no picker shows any more, but a
    program that already used it can still be saved unchanged."""
    d = await _seeded(test_db)
    headers, _ = await actor()
    target = d["venue"]["Lucky Square Lt. 5"] if ref == "venue_id" else d["level"]["Swift"]
    slot = {"weekday": 1, "start_time": "16:00", "end_time": "18:00", ref: str(target.id)}
    takes = [str(d["level"]["Swift"].id)] if ref == "class_level_id" else []

    res = await async_client.post(
        f"{API}/programs", json={"name": _name(), "level_ids": takes, "slots": [slot]}, headers=headers
    )
    assert res.status_code == 201, res.text
    pid = res.json()["data"]["id"]

    path = "venues" if ref == "venue_id" else "class-levels"
    res = await async_client.patch(f"{API}/{path}/{target.id}", json={"is_active": False}, headers=headers)
    assert res.status_code == 200, res.text

    # New program: refused.
    res = await async_client.post(
        f"{API}/programs", json={"name": _name(), "level_ids": takes, "slots": [slot]}, headers=headers
    )
    assert res.status_code == 422
    assert "nonaktif" in res.text

    # Existing program saved as it is (plus one more slot on the same day): fine.
    res = await async_client.patch(
        f"{API}/programs/{pid}",
        json={"slots": [slot, {**slot, "weekday": 3}]},
        headers=headers,
    )
    assert res.status_code == 200, res.text

    # Leave the shared seed as found.
    await async_client.delete(f"{API}/programs/{pid}", headers=headers)
    await async_client.patch(f"{API}/{path}/{target.id}", json={"is_active": True}, headers=headers)


@pytest.mark.asyncio
async def test_seed_sets_move_up_requirements_and_who_joins_which_program(test_db):
    d = await _seeded(test_db)
    swift, c3 = d["level"]["Swift"], d["level"]["Canopus 3"]
    assert (swift.promo_attendance_pct, swift.promo_material_pct, swift.promo_min_months) == (75, 100, 3)
    assert (c3.promo_attendance_pct, c3.promo_min_months, c3.promo_exam) == (85, 6, True)
    progs = {p.name: {lv.name for lv in p.levels} for p in (await test_db.execute(select(Program))).scalars()}
    assert progs["Fun Holiday"] == {"Swift"}
    assert "Swift" not in progs["Street Rolling"]
    assert len(progs["Latihan bersama semua level"]) == 5


@pytest.mark.asyncio
async def test_move_up_requirements_are_edited_and_bounded(async_client, test_db, actor):
    d = await _seeded(test_db)
    headers, _ = await actor()
    lid = d["level"]["Canopus 2"].id
    res = await async_client.patch(
        f"{API}/class-levels/{lid}",
        json={"promo_attendance_pct": 90, "promo_min_months": 5, "promo_exam": False},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()["data"]
    assert (body["promo_attendance_pct"], body["promo_material_pct"], body["promo_min_months"], body["promo_exam"]) == (
        90, 100, 5, False,
    )
    res = await async_client.patch(f"{API}/class-levels/{lid}", json={"promo_attendance_pct": 101}, headers=headers)
    assert res.status_code == 422
    await async_client.patch(
        f"{API}/class-levels/{lid}",
        json={"promo_attendance_pct": 80, "promo_min_months": 4, "promo_exam": True},
        headers=headers,
    )


@pytest.mark.asyncio
async def test_program_levels_are_saved_and_slots_must_fit_them(async_client, test_db, actor):
    d = await _seeded(test_db)
    headers, _ = await actor()
    swift, c1 = str(d["level"]["Swift"].id), str(d["level"]["Canopus 1"].id)
    slot = {"weekday": 1, "start_time": "16:00", "end_time": "18:00", "class_level_id": c1}

    # A slot for a class the program does not take is refused.
    res = await async_client.post(
        f"{API}/programs", json={"name": _name(), "level_ids": [swift], "slots": [slot]}, headers=headers
    )
    assert res.status_code == 422
    assert "ikut program" in res.text

    res = await async_client.post(
        f"{API}/programs", json={"name": _name(), "level_ids": [swift, c1], "slots": [slot]}, headers=headers
    )
    assert res.status_code == 201, res.text
    pid = res.json()["data"]["id"]
    assert set(res.json()["data"]["level_ids"]) == {swift, c1}

    # Dropping the class its slot is for is refused; dropping the other is fine.
    res = await async_client.patch(f"{API}/programs/{pid}", json={"level_ids": [swift]}, headers=headers)
    assert res.status_code == 422
    res = await async_client.patch(f"{API}/programs/{pid}", json={"level_ids": [c1]}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["level_ids"] == [c1]

    # A class a program takes counts as used, so it cannot be deleted.
    res = await async_client.delete(f"{API}/class-levels/{c1}", headers=headers)
    assert res.status_code == 409
    await async_client.delete(f"{API}/programs/{pid}", headers=headers)


@pytest.mark.asyncio
async def test_unknown_program_kind_is_refused(async_client, test_db, actor):
    await _seeded(test_db)
    headers, _ = await actor()
    res = await async_client.post(f"{API}/programs", json={"name": _name(), "kind": "weekly"}, headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_seed_fills_every_slot_in_one_go(test_db):
    """Half a seed is worse than none: programs would lose the slots of
    classes that were not there yet."""
    await _seeded(test_db)
    slots = (await test_db.execute(select(func.count()).select_from(ProgramSlot))).scalar_one()
    assert slots == 13


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [TrainingDiscipline, TrainingTier, Venue, Program])
async def test_database_refuses_a_duplicate_name(test_db, model):
    """The service check can be raced; the unique index is what holds."""
    await _seeded(test_db)
    existing = (await test_db.execute(select(model.name).limit(1))).scalar_one()
    test_db.add(model(name=existing.upper()))
    with pytest.raises(IntegrityError):
        await test_db.commit()
    await test_db.rollback()
