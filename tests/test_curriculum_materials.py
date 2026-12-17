"""Curriculum materials (design v3 board 07/08, inside Kelola pelatihan).

The Head Coach writes materials and they are used once active; no approval.
What must hold: materials live in subcategories; prerequisites never loop and
never come from a higher tier; a material others build on, and a
subcategory, tier or discipline a material uses, cannot be deleted.
"""
import uuid

import pytest
from sqlalchemy import select

from app.core.curriculum_seed import seed_curriculum_categories
from app.core.training_seed import seed_training
from app.models.curriculum import CurriculumCategory
from app.models.training import TrainingDiscipline, TrainingTier
from tests.test_training import actor  # noqa: F401  (fixture)

API = "/api/v1/curriculum/materials"
MANAGE = ["curriculum.read", "curriculum.create", "curriculum.update", "curriculum.delete"]


async def _refs(test_db):
    await seed_curriculum_categories(test_db)
    await seed_training(test_db)
    cats = {r.code: r for r in (await test_db.execute(select(CurriculumCategory))).scalars()}
    tiers = {r.name: r for r in (await test_db.execute(select(TrainingTier))).scalars()}
    discs = {r.name: r for r in (await test_db.execute(select(TrainingDiscipline))).scalars()}
    return cats, tiers, discs


def _sub(cats, name):
    return next(c for c in cats.values() if c.parent_id is not None and c.name == name)


def _body(cats, tiers, name=None, **extra):
    return {
        "subcategory_id": str(_sub(cats, "Edge & belok").id),
        "name": name or f"Materi {uuid.uuid4().hex[:6]}",
        "tier_id": str(tiers["Menengah"].id),
        **extra,
    }


@pytest.mark.asyncio
async def test_a_full_material_card_is_saved_and_read_back(async_client, test_db, actor):  # noqa: F811
    cats, tiers, discs = await _refs(test_db)
    headers, _ = await actor(MANAGE)
    body = _body(
        cats, tiers,
        objective="Menikung ke kiri dengan menyilangkan kaki kanan.",
        steps=["Masuk tikungan rendah", "Kaki kanan menyilang", "Kaki kiri mendorong keluar"],
        mistakes=[{"mistake": "Bahu ikut berputar", "cue": "Bahu sejajar lintasan"}],
        rubric=["Belum bisa menyilang", "Menyilang tapi melambat", "Stabil 1 putaran", "Cepat 3 putaran"],
        risk="medium", protective_gear="Helm, lutut, siku", equipment="Cone lingkaran",
        dose="15 mnt · 6 putaran", video_url="https://example.com/v",
        discipline_ids=[str(discs["Speed Slalom"].id)],
    )
    res = await async_client.post(API, json=body, headers=headers)
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["steps"] == body["steps"] and data["rubric"] == body["rubric"]
    assert data["mistakes"] == body["mistakes"] and data["risk"] == "medium"
    assert data["discipline_ids"] == [str(discs["Speed Slalom"].id)]
    # "Wajib naik level" comes from the subcategory when not given.
    assert data["required"] is _sub(cats, "Edge & belok").default_required
    assert data["is_active"] is True

    listed = (await async_client.get(API, headers=headers)).json()["data"]
    assert any(m["id"] == data["id"] for m in listed)


@pytest.mark.asyncio
async def test_material_goes_in_a_subcategory_not_a_top_category(async_client, test_db, actor):  # noqa: F811
    cats, tiers, _ = await _refs(test_db)
    headers, _ = await actor(MANAGE)
    body = _body(cats, tiers, subcategory_id=str(cats["teknik"].id))
    res = await async_client.post(API, json=body, headers=headers)
    assert res.status_code == 422
    assert "subkategori" in res.text


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"rubric": ["satu", "dua", "tiga"]},
    {"rubric": ["satu"]},
    {"risk": "extreme"},
    {"video_url": "bukan tautan"},
    {"measurement": "feeling"},
])
async def test_bad_card_fields_are_refused(async_client, test_db, actor, bad):  # noqa: F811
    cats, tiers, _ = await _refs(test_db)
    headers, _ = await actor(MANAGE)
    res = await async_client.post(API, json=_body(cats, tiers, **bad), headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_a_material_without_rubric_is_fine(async_client, test_db, actor):  # noqa: F811
    cats, tiers, _ = await _refs(test_db)
    headers, _ = await actor(MANAGE)
    res = await async_client.post(API, json=_body(cats, tiers, rubric=[]), headers=headers)
    assert res.status_code == 201, res.text
    assert res.json()["data"]["rubric"] == []


@pytest.mark.asyncio
async def test_clearing_the_measurement_falls_back_to_the_subcategory(async_client, test_db, actor):  # noqa: F811
    cats, tiers, _ = await _refs(test_db)
    headers, _ = await actor(MANAGE)
    res = await async_client.post(API, json=_body(cats, tiers, measurement="numeric"), headers=headers)
    assert res.status_code == 201 and res.json()["data"]["measurement"] == "numeric"
    mid = res.json()["data"]["id"]
    res = await async_client.patch(f"{API}/{mid}", json={"measurement": None}, headers=headers)
    assert res.status_code == 200 and res.json()["data"]["measurement"] is None
    # Other fields stay as they were when not sent.
    res = await async_client.patch(f"{API}/{mid}", json={"name": f"Ganti {uuid.uuid4().hex[:4]}"}, headers=headers)
    assert res.json()["data"]["measurement"] is None


@pytest.mark.asyncio
async def test_names_are_unique_ignoring_case(async_client, test_db, actor):  # noqa: F811
    cats, tiers, _ = await _refs(test_db)
    headers, _ = await actor(MANAGE)
    name = f"T-stop {uuid.uuid4().hex[:4]}"
    assert (await async_client.post(API, json=_body(cats, tiers, name), headers=headers)).status_code == 201
    res = await async_client.post(API, json=_body(cats, tiers, name.upper()), headers=headers)
    assert res.status_code == 409


@pytest.mark.asyncio
async def test_prerequisites_never_loop_nor_come_from_a_higher_tier(async_client, test_db, actor):  # noqa: F811
    cats, tiers, _ = await _refs(test_db)
    headers, _ = await actor(MANAGE)

    async def make(tier, prereqs=()):
        res = await async_client.post(
            API,
            json=_body(cats, tiers, tier_id=str(tiers[tier].id), prerequisite_ids=list(prereqs)),
            headers=headers,
        )
        assert res.status_code == 201, res.text
        return res.json()["data"]["id"]

    a = await make("Menengah")
    b = await make("Menengah", [a])
    c = await make("Menengah", [b])

    # a -> b -> c already; making c a prerequisite of a closes a loop.
    res = await async_client.patch(f"{API}/{a}", json={"prerequisite_ids": [c]}, headers=headers)
    assert res.status_code == 422 and "melingkar" in res.text
    res = await async_client.patch(f"{API}/{a}", json={"prerequisite_ids": [a]}, headers=headers)
    assert res.status_code == 422

    # A Pemula material may not wait on a Menengah one.
    res = await async_client.post(
        API,
        json=_body(cats, tiers, tier_id=str(tiers["Pemula"].id), prerequisite_ids=[c]),
        headers=headers,
    )
    assert res.status_code == 422 and "lebih tinggi" in res.text

    # Moving a material up is fine; moving a prerequisite above what needs it is not.
    res = await async_client.patch(f"{API}/{c}", json={"tier_id": str(tiers["Mahir"].id)}, headers=headers)
    assert res.status_code == 200, res.text
    res = await async_client.patch(f"{API}/{a}", json={"tier_id": str(tiers["Mahir"].id)}, headers=headers)
    assert res.status_code == 422 and "prasyarat" in res.text
    res = await async_client.patch(f"{API}/{c}", json={"tier_id": str(tiers["Pemula"].id)}, headers=headers)
    assert res.status_code == 422 and "lebih tinggi" in res.text


@pytest.mark.asyncio
async def test_a_material_others_build_on_is_switched_off_not_deleted(async_client, test_db, actor):  # noqa: F811
    cats, tiers, _ = await _refs(test_db)
    headers, _ = await actor(MANAGE)
    a = (await async_client.post(API, json=_body(cats, tiers), headers=headers)).json()["data"]["id"]
    b = (
        await async_client.post(API, json=_body(cats, tiers, prerequisite_ids=[a]), headers=headers)
    ).json()["data"]["id"]

    res = await async_client.delete(f"{API}/{a}", headers=headers)
    assert res.status_code == 409 and "prasyarat" in res.text
    res = await async_client.patch(f"{API}/{a}", json={"is_active": False}, headers=headers)
    assert res.status_code == 200 and res.json()["data"]["is_active"] is False

    # Without dependants it goes.
    assert (await async_client.delete(f"{API}/{b}", headers=headers)).status_code == 200
    assert (await async_client.delete(f"{API}/{a}", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_things_a_material_uses_cannot_be_deleted(async_client, test_db, actor):  # noqa: F811
    cats, tiers, discs = await _refs(test_db)
    headers, _ = await actor(MANAGE + ["training.read", "training.create", "training.delete"])
    sub = _sub(cats, "Mundur & transisi")
    tier = (
        await async_client.post(
            "/api/v1/training/tiers", json={"name": f"Tier {uuid.uuid4().hex[:5]}"}, headers=headers
        )
    ).json()["data"]
    disc_id = str(discs["Freestyle Slides"].id)
    res = await async_client.post(
        API,
        json=_body(cats, tiers, subcategory_id=str(sub.id), tier_id=tier["id"], discipline_ids=[disc_id]),
        headers=headers,
    )
    assert res.status_code == 201, res.text
    mid = res.json()["data"]["id"]

    res = await async_client.delete(f"/api/v1/curriculum/categories/{sub.id}", headers=headers)
    assert res.status_code == 409 and "materi" in res.text
    res = await async_client.delete(f"/api/v1/training/tiers/{tier['id']}", headers=headers)
    assert res.status_code == 409
    used = {
        d["id"]: d["used"]
        for d in (await async_client.get("/api/v1/training/disciplines", headers=headers)).json()["data"]
    }
    assert used[disc_id] >= 1

    await async_client.delete(f"{API}/{mid}", headers=headers)
    res = await async_client.delete(f"/api/v1/training/tiers/{tier['id']}", headers=headers)
    assert res.status_code == 200


@pytest.mark.asyncio
async def test_coaches_read_and_only_curriculum_managers_write(async_client, test_db, actor):  # noqa: F811
    cats, tiers, _ = await _refs(test_db)
    reader, _ = await actor(["curriculum.read"])
    assert (await async_client.get(API, headers=reader)).status_code == 200
    assert (await async_client.post(API, json=_body(cats, tiers), headers=reader)).status_code == 403
    nobody, _ = await actor(["dashboard.read"])
    assert (await async_client.get(API, headers=nobody)).status_code == 403
