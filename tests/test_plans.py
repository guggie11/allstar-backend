"""Pelatihan studio: monthly training plans (PRD F-33)."""
import uuid
from datetime import date, time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.core.curriculum_seed import seed_curriculum_categories
from app.core.seed import SEED_MENUS
from app.models.curriculum import CurriculumCategory, CurriculumMaterial
from app.models.training import Program, ProgramSlot
from tests.test_training import _seeded, actor  # noqa: F401  (fixture)

API = "/api/v1/training/plans"
COACHES = "/api/v1/training/coach-profiles"


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    """The test database is shared: other tests count programs and slots."""
    yield
    from sqlalchemy import delete

    from app.models.plan import TrainingPlan

    await test_db.rollback()
    for plan in (await test_db.execute(select(TrainingPlan))).scalars():
        await test_db.delete(plan)
    await test_db.flush()
    progs = [p.id for p in (await test_db.execute(select(Program).where(Program.name.like("Plan prog %")))).scalars()]
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.program_id.in_(progs)))
    for prog in (await test_db.execute(select(Program).where(Program.id.in_(progs)))).scalars():
        prog.levels = []
        await test_db.delete(prog)
    await test_db.execute(delete(CurriculumMaterial).where(CurriculumMaterial.name.like("Plan materi %")))
    await test_db.commit()


async def _setup(test_db):
    """A class and a program meeting it on Saturdays (one slot just for it) and Wednesdays."""
    await seed_curriculum_categories(test_db)
    d = await _seeded(test_db)
    level = d["level"]["Canopus 2"]
    other = d["level"]["Swift"]
    program = Program(id=uuid.uuid4(), name=f"Plan prog {uuid.uuid4().hex[:6]}", kind="regular", order_index=99,
                      levels=[level, other])
    test_db.add(program)
    await test_db.flush()
    test_db.add_all([
        ProgramSlot(id=uuid.uuid4(), program_id=program.id, weekday=5, start_time=time(10), end_time=time(14),
                    class_level_id=level.id),
        ProgramSlot(id=uuid.uuid4(), program_id=program.id, weekday=5, start_time=time(10), end_time=time(12),
                    class_level_id=other.id),
        ProgramSlot(id=uuid.uuid4(), program_id=program.id, weekday=2, start_time=time(18, 30),
                    end_time=time(20, 30)),
    ])
    sub = (await test_db.execute(select(CurriculumCategory).where(CurriculumCategory.parent_id.is_not(None)))).scalars().first()
    mats = [CurriculumMaterial(id=uuid.uuid4(), subcategory_id=sub.id, tier_id=level.tier_id,
                               name=f"Plan materi {uuid.uuid4().hex[:6]}") for _ in range(3)]
    test_db.add_all(mats)
    await test_db.commit()
    # Plain ids: requests commit the shared session, which expires these rows.
    return d, str(level.id), str(program.id), [str(m.id) for m in mats]


async def _coach(async_client, headers):
    with patch("app.api.v1.training.router.send_invitation_email", new=AsyncMock()):
        res = await async_client.post(COACHES, json={"name": "C", "email": f"c-{uuid.uuid4().hex[:8]}@example.com"},
                                      headers=headers)
    return res.json()["data"]["coach"]


def _session_body(s, coach_ids=(), items=()):
    return {"date": s["date"], "start_time": s["start_time"], "end_time": s["end_time"],
            "venue_id": s["venue_id"], "coach_ids": list(coach_ids), "items": list(items)}


@pytest.mark.asyncio
async def test_a_new_plan_gets_the_sessions_of_its_slots(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    _, level, program, _ = await _setup(test_db)
    body = {"class_level_id": level, "program_id": program, "month": "2027-01-15"}

    res = await async_client.get(f"{API}/preview", params={k: body[k] for k in body}, headers=headers)
    assert res.status_code == 200, res.text
    preview = res.json()["data"]

    res = await async_client.post(API, json=body, headers=headers)
    assert res.status_code == 201, res.text
    plan = res.json()["data"]
    assert plan["month"] == "2027-01-01" and plan["status"] == "draft"
    # January 2027: 5 Saturdays (10-14, not the other class's 10-12) and 4 Wednesdays.
    sessions = plan["sessions"]
    assert len(sessions) == 9 == len(preview)
    sat = [s for s in sessions if date.fromisoformat(s["date"]).weekday() == 5]
    assert len(sat) == 5 and {(s["start_time"], s["end_time"]) for s in sat} == {("10:00:00", "14:00:00")}
    assert [s["date"] for s in sessions] == sorted(s["date"] for s in sessions)

    again = await async_client.post(API, json=body, headers=headers)
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_a_program_that_does_not_take_the_class_is_refused(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    d, _, program, _ = await _setup(test_db)
    sirius = str(d["level"]["Sirius"].id)
    res = await async_client.post(API, json={"class_level_id": sirius,
                                             "program_id": program, "month": "2027-01-01"}, headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_the_lead_coach_is_on_duty_by_default(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    _, level, program, _ = await _setup(test_db)
    coach = await _coach(async_client, headers)
    await async_client.patch(f"{COACHES}/{coach['id']}", json={"level_ids": [level]}, headers=headers)
    res = await async_client.post(API, json={"class_level_id": level, "program_id": program,
                                             "month": "2027-02-01"}, headers=headers)
    assert {tuple(s["coach_ids"]) for s in res.json()["data"]["sessions"]} == {(coach["user_id"],)}
    await async_client.patch(f"{COACHES}/{coach['id']}", json={"level_ids": []}, headers=headers)


@pytest.mark.asyncio
async def test_saving_replaces_sessions_and_editing_a_published_plan_makes_it_a_draft(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    _, level, program, mats = await _setup(test_db)
    coach = await _coach(async_client, headers)
    plan = (await async_client.post(API, json={"class_level_id": level, "program_id": program,
                                                "month": "2027-03-01"}, headers=headers)).json()["data"]
    first, second = plan["sessions"][0], plan["sessions"][1]
    items = [{"material_id": mats[1], "minutes": 30}, {"material_id": mats[0], "minutes": 45}]
    body = {"sessions": [_session_body(first, [coach["user_id"]], items), _session_body(second)]}

    res = await async_client.put(f"{API}/{plan['id']}", json=body, headers=headers)
    assert res.status_code == 200, res.text
    saved = res.json()["data"]
    assert len(saved["sessions"]) == 2
    assert [(i["material_id"], i["minutes"]) for i in saved["sessions"][0]["items"]] == [
        (mats[1], 30), (mats[0], 45)]
    assert saved["sessions"][0]["coach_ids"] == [coach["user_id"]]

    res = await async_client.post(f"{API}/{plan['id']}/publish", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "published" and res.json()["data"]["published_at"]

    res = await async_client.put(f"{API}/{plan['id']}", json=body, headers=headers)
    assert res.json()["data"]["status"] == "draft" and res.json()["data"]["published_at"] is None

    summary = (await async_client.get(API, params={"month": "2027-03-01"}, headers=headers)).json()["data"]
    mine = next(p for p in summary if p["id"] == plan["id"])
    assert (mine["sessions_total"], mine["sessions_filled"]) == (2, 1)


@pytest.mark.asyncio
async def test_publishing_needs_coaches_and_time(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    _, level, program, mats = await _setup(test_db)
    coach = await _coach(async_client, headers)
    plan = (await async_client.post(API, json={"class_level_id": level, "program_id": program,
                                                "month": "2027-04-01"}, headers=headers)).json()["data"]
    s = plan["sessions"][0]  # a Saturday-or-Wednesday session; use its own length
    length = (int(s["end_time"][:2]) * 60 + int(s["end_time"][3:5])) - (int(s["start_time"][:2]) * 60 + int(s["start_time"][3:5]))

    # Nothing planned yet.
    assert (await async_client.post(f"{API}/{plan['id']}/publish", headers=headers)).status_code == 422

    async def save(coaches, minutes):
        body = {"sessions": [_session_body(s, coaches, [{"material_id": mats[0], "minutes": minutes}])]}
        assert (await async_client.put(f"{API}/{plan['id']}", json=body, headers=headers)).status_code == 200

    await save([], 30)  # no coach on duty
    res = await async_client.post(f"{API}/{plan['id']}/publish", headers=headers)
    assert res.status_code == 422 and "coach" in res.json()["error"]["message"]

    await save([coach["user_id"]], length + 1)  # longer than the session
    res = await async_client.post(f"{API}/{plan['id']}/publish", headers=headers)
    assert res.status_code == 422 and "melebihi" in res.json()["error"]["message"]

    await save([coach["user_id"]], length)
    assert (await async_client.post(f"{API}/{plan['id']}/publish", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_saving_checks_dates_coaches_and_materials(async_client, test_db, actor, create_test_user):  # noqa: F811
    headers, _ = await actor()
    _, level, program, mats = await _setup(test_db)
    plan = (await async_client.post(API, json={"class_level_id": level, "program_id": program,
                                                "month": "2027-05-01"}, headers=headers)).json()["data"]
    s = plan["sessions"][0]

    async def put(session):
        return await async_client.put(f"{API}/{plan['id']}", json={"sessions": [session]}, headers=headers)

    assert (await put({**_session_body(s), "date": "2027-06-01"})).status_code == 422  # other month
    not_coach = await create_test_user(email=f"x-{uuid.uuid4().hex[:6]}@example.com", password="Str0ng@Pass1")
    assert (await put(_session_body(s, [str(not_coach.id)]))).status_code == 422
    assert (await put(_session_body(s, [], [{"material_id": str(uuid.uuid4()), "minutes": 10}]))).status_code == 422
    assert (await put({**_session_body(s), "end_time": s["start_time"]})).status_code == 422
    assert (await put({**_session_body(s), "venue_id": str(uuid.uuid4())})).status_code == 422  # no such venue
    # A session added by hand on another day of the month is fine.
    extra = {**_session_body(s), "date": "2027-05-31"}
    res = await put(extra)
    assert res.status_code == 200 and res.json()["data"]["sessions"][0]["date"] == "2027-05-31"


@pytest.mark.asyncio
async def test_a_planned_material_cannot_be_deleted_and_a_published_plan_stays(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor(["training.read", "training.create", "training.update", "training.delete",
                              "curriculum.read", "curriculum.delete"])
    _, level, program, mats = await _setup(test_db)
    coach = await _coach(async_client, headers)
    plan = (await async_client.post(API, json={"class_level_id": level, "program_id": program,
                                                "month": "2027-07-01"}, headers=headers)).json()["data"]
    s = plan["sessions"][0]
    body = {"sessions": [_session_body(s, [coach["user_id"]], [{"material_id": mats[2], "minutes": 10}])]}
    await async_client.put(f"{API}/{plan['id']}", json=body, headers=headers)
    await async_client.post(f"{API}/{plan['id']}/publish", headers=headers)

    assert (await async_client.delete(f"/api/v1/curriculum/materials/{mats[2]}", headers=headers)).status_code == 409
    assert (await async_client.delete(f"{API}/{plan['id']}", headers=headers)).status_code == 409
    await async_client.put(f"{API}/{plan['id']}", json=body, headers=headers)  # back to draft
    assert (await async_client.delete(f"{API}/{plan['id']}", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_reading_needs_training_read_and_planning_needs_more(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor(["dashboard.read"])
    assert (await async_client.get(API, headers=headers)).status_code == 403
    headers, _ = await actor(["training.read"])
    assert (await async_client.get(API, headers=headers)).status_code == 200
    res = await async_client.post(API, json={"class_level_id": str(uuid.uuid4()), "program_id": str(uuid.uuid4()),
                                             "month": "2027-01-01"}, headers=headers)
    assert res.status_code == 403


def test_the_studio_menu_follows_kelola_pelatihan():
    by_path = {m["path"]: m for m in SEED_MENUS}
    order = [by_path[p]["order_index"] for p in ("/training", "/studio", "/coaches", "/master-data")]
    assert order == sorted(order) and len(set(order)) == 4
    assert by_path["/studio"]["required_permission"] == "training.read"
