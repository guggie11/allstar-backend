"""Sesi latihan (4.4) + Dashboard coach (4.1), Tahap 1 (kontrak sesi-latihan.md)."""
import uuid
from datetime import date, time, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.api.v1.sessions import service
from app.core.seed import seed_permissions, seed_role_permissions, seed_roles
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumCategory, CurriculumMaterial
from app.models.notification import Notification
from app.models.plan import PlanItem, PlanSession, TrainingPlan
from app.models.rbac import Role
from app.models.registration import Athlete
from app.models.session import SessionEvent, TrainingSession
from app.models.training import (
    ClassLevel,
    ClassLevelCoach,
    Program,
    ProgramSlot,
    TrainingTier,
    Venue,
)
from app.models.user import User

API = "/api/v1/sessions"
PASSWORD = "Str0ng@Pass1"


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    """The test database is shared across the whole suite (test_training.py
    asserts absolute row counts) — every level/program/venue/slot/session
    this file creates must be gone again once the test ends."""
    yield
    from sqlalchemy import delete

    from app.models.curriculum import CurriculumCategory, CurriculumMaterial
    from app.models.plan import TrainingPlan
    from app.models.session import (
        SessionAttendance,
        SessionEvent,
        SessionScore,
        TrainingSessionCoach,
    )
    from app.models.training import ClassLevelCoach

    await test_db.rollback()
    progs = [p.id for p in (await test_db.execute(select(Program).where(Program.name.like("SL program %")))).scalars()]
    levels = [lv.id for lv in (await test_db.execute(select(ClassLevel).where(ClassLevel.name.like("SL level %")))).scalars()]
    tiers = [t.id for t in (await test_db.execute(select(TrainingTier).where(TrainingTier.name.like("SL tier %")))).scalars()]
    venues = [v.id for v in (await test_db.execute(select(Venue).where(Venue.name.like("SL venue %")))).scalars()]
    mats = [
        m.id for m in (await test_db.execute(select(CurriculumMaterial).where(CurriculumMaterial.name.like("SL materi %")))).scalars()
    ]
    cats = [
        c for c in (await test_db.execute(select(CurriculumCategory).where(CurriculumCategory.code.like("sl-%")))).scalars()
    ]
    athletes = [
        a.id for a in (await test_db.execute(select(Athlete).where(Athlete.name.like("Atlet %")))).scalars()
    ]
    slots = [s.id for s in (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id.in_(progs)))).scalars()]
    sessions = [
        s.id for s in (await test_db.execute(select(TrainingSession).where(TrainingSession.program_slot_id.in_(slots)))).scalars()
    ]

    await test_db.execute(delete(SessionEvent).where(SessionEvent.session_id.in_(sessions)))
    await test_db.execute(delete(SessionScore).where(SessionScore.session_id.in_(sessions)))
    await test_db.execute(delete(SessionAttendance).where(SessionAttendance.session_id.in_(sessions)))
    await test_db.execute(delete(TrainingSessionCoach).where(TrainingSessionCoach.session_id.in_(sessions)))
    await test_db.execute(delete(TrainingSession).where(TrainingSession.id.in_(sessions)))
    for plan in (await test_db.execute(select(TrainingPlan).where(TrainingPlan.program_id.in_(progs)))).scalars():
        await test_db.delete(plan)
    await test_db.flush()
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(ClassLevelCoach).where(ClassLevelCoach.class_level_id.in_(levels)))
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(slots)))
    for prog in (await test_db.execute(select(Program).where(Program.id.in_(progs)))).scalars():
        prog.levels = []
        await test_db.delete(prog)
    await test_db.execute(delete(CurriculumMaterial).where(CurriculumMaterial.id.in_(mats)))
    # Subcategories (parent_id set) before their parent category:
    # CurriculumCategory.parent_id is ON DELETE RESTRICT.
    await test_db.execute(
        delete(CurriculumCategory).where(CurriculumCategory.id.in_([c.id for c in cats if c.parent_id is not None]))
    )
    await test_db.execute(
        delete(CurriculumCategory).where(CurriculumCategory.id.in_([c.id for c in cats if c.parent_id is None]))
    )
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id.in_(levels)))
    await test_db.execute(delete(TrainingTier).where(TrainingTier.id.in_(tiers)))
    await test_db.execute(delete(Venue).where(Venue.id.in_(venues)))
    await test_db.commit()


async def _role_headers(async_client, test_db, create_test_user, assign_role, slug: str):
    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)
    role = (await test_db.execute(select(Role).where(Role.slug == slug))).scalar_one()
    email = f"sl-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email, password=PASSWORD)
    await assign_role(user, role)
    res = await async_client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    csrf = res.cookies.get("csrf_token", "")
    headers = {
        "Authorization": f"Bearer {res.json()['data']['access_token']}",
        "X-CSRF-Token": csrf,
        # Logging several users into the SAME async_client overwrites the
        # shared cookie jar's csrf_token on every login; pin each user's own
        # token explicitly so a later login does not invalidate this one's
        # earlier-issued headers.
        "Cookie": f"csrf_token={csrf}",
    }
    return headers, user


async def _make_coach(test_db, user: User) -> CoachProfile:
    profile = CoachProfile(id=uuid.uuid4(), user_id=user.id, position="coach", status="active")
    test_db.add(profile)
    await test_db.commit()
    await test_db.refresh(profile)
    return profile


def _next_weekday(weekday: int) -> date:
    """Next date (today or later) landing on `weekday`, far enough ahead
    that generated sessions never collide with another test's data."""
    base = date.today() + timedelta(days=14)
    return base + timedelta(days=(weekday - base.weekday()) % 7)


@pytest.fixture
async def world(test_db, create_test_user, assign_role, async_client):
    """One level, one program/slot (Saturday), two active athletes (+1
    cuti, +1 nonaktif excluded), a coach assigned to the level, and a
    published plan with one scored material for that exact Saturday.
    """
    tier = TrainingTier(id=uuid.uuid4(), name=f"SL tier {uuid.uuid4().hex[:6]}", order_index=0)
    level = ClassLevel(id=uuid.uuid4(), name=f"SL level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
    venue = Venue(id=uuid.uuid4(), name=f"SL venue {uuid.uuid4().hex[:6]}")
    program = Program(id=uuid.uuid4(), name=f"SL program {uuid.uuid4().hex[:6]}", kind="regular", levels=[level])
    test_db.add_all([tier, level, venue, program])
    await test_db.flush()

    session_date = _next_weekday(5)  # Saturday
    slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=5, start_time=time(10, 0), end_time=time(12, 0),
        venue_id=venue.id, class_level_id=level.id,
    )
    test_db.add(slot)
    await test_db.flush()

    coach_headers, coach_user = await _role_headers(async_client, test_db, create_test_user, assign_role, "coach")
    coach_profile = await _make_coach(test_db, coach_user)
    test_db.add(ClassLevelCoach(class_level_id=level.id, coach_profile_id=coach_profile.id, position=1))

    other_headers, other_user = await _role_headers(async_client, test_db, create_test_user, assign_role, "coach")
    await _make_coach(test_db, other_user)  # not assigned to this level

    hc_headers, hc_user = await _role_headers(async_client, test_db, create_test_user, assign_role, "head-coach")

    def _athlete(name, status):
        return Athlete(
            id=uuid.uuid4(), account_id=coach_user.id, is_self=True, name=name, birth_date=date(2015, 1, 1),
            sex="L", experience="none", gear="complete", program_id=program.id, status=status, level_id=level.id,
        )

    a1 = _athlete(f"Atlet A {uuid.uuid4().hex[:6]}", "active")
    a2 = _athlete(f"Atlet B {uuid.uuid4().hex[:6]}", "active")
    a_cuti = _athlete(f"Atlet Cuti {uuid.uuid4().hex[:6]}", "cuti")
    a_non = _athlete(f"Atlet Non {uuid.uuid4().hex[:6]}", "nonaktif")
    test_db.add_all([a1, a2, a_cuti, a_non])

    cat = CurriculumCategory(
        id=uuid.uuid4(), parent_id=None, code=f"sl-{uuid.uuid4().hex[:6]}", name=f"SL kat {uuid.uuid4().hex[:6]}",
    )
    test_db.add(cat)
    await test_db.flush()
    sub = CurriculumCategory(
        id=uuid.uuid4(), parent_id=cat.id, code=f"sl-sub-{uuid.uuid4().hex[:6]}",
        name=f"SL subkat {uuid.uuid4().hex[:6]}",
    )
    test_db.add(sub)
    await test_db.flush()
    material = CurriculumMaterial(
        id=uuid.uuid4(), subcategory_id=sub.id, tier_id=tier.id, name=f"SL materi {uuid.uuid4().hex[:6]}",
    )
    test_db.add(material)
    await test_db.flush()

    plan = TrainingPlan(
        id=uuid.uuid4(), class_level_id=level.id, program_id=program.id, month=session_date.replace(day=1),
        status="published",
        sessions=[
            PlanSession(
                id=uuid.uuid4(), date=session_date, start_time=time(10, 0), end_time=time(12, 0), venue_id=venue.id,
                items=[PlanItem(id=uuid.uuid4(), material_id=material.id, minutes=30, position=0)],
            )
        ],
    )
    test_db.add(plan)
    await test_db.commit()

    return {
        "level": level, "program": program, "slot": slot, "session_date": session_date,
        "coach_headers": coach_headers, "coach_user": coach_user, "coach_profile": coach_profile,
        "other_headers": other_headers, "other_user": other_user,
        "hc_headers": hc_headers, "hc_user": hc_user,
        "athletes": [a1, a2], "a_cuti": a_cuti, "a_non": a_non, "material": material,
    }


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


@pytest.mark.asyncio
async def test_week_generates_idempotently_and_lists_roster_correctly(async_client, test_db, world):
    monday = _monday(world["session_date"])
    res1 = await async_client.get(API, params={"week": monday.isoformat()}, headers=world["coach_headers"])
    assert res1.status_code == 200, res1.text
    items1 = res1.json()["data"]["items"]
    matching = [i for i in items1 if i["date"] == world["session_date"].isoformat()]
    assert len(matching) == 1
    assert matching[0]["has_materials"] is True

    res2 = await async_client.get(API, params={"week": monday.isoformat()}, headers=world["coach_headers"])
    items2 = res2.json()["data"]["items"]
    assert len(items2) == len(items1), "regenerating the same week must not duplicate sessions"


async def _session_id(test_db, world) -> uuid.UUID:
    await service.ensure_week(test_db, _monday(world["session_date"]))
    row = (
        await test_db.execute(
            select(TrainingSession).where(
                TrainingSession.program_slot_id == world["slot"].id, TrainingSession.date == world["session_date"]
            )
        )
    ).scalar_one()
    return row.id


@pytest.mark.asyncio
async def test_roster_excludes_cuti_and_nonaktif(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    res = await async_client.get(f"{API}/{sid}", headers=world["coach_headers"])
    assert res.status_code == 200, res.text
    names = {a["name"] for a in res.json()["data"]["athletes"]}
    assert {a.name for a in world["athletes"]} == names
    assert world["a_cuti"].name not in names
    assert world["a_non"].name not in names


@pytest.mark.asyncio
async def test_unassigned_coach_gets_404_sabotage(async_client, test_db, world):
    """Sabotage 1: an unassigned coach must not see or act on the session."""
    sid = await _session_id(test_db, world)
    res = await async_client.get(f"{API}/{sid}", headers=world["other_headers"])
    assert res.status_code == 404, res.text
    res2 = await async_client.post(
        f"{API}/{sid}/athletes/{world['athletes'][0].id}/checkin", json={"status": "hadir"},
        headers=world["other_headers"],
    )
    assert res2.status_code == 404, res2.text


@pytest.mark.asyncio
async def test_score_without_checkin_is_refused_sabotage(async_client, test_db, world):
    """Sabotage 2: scoring a not-checked-in athlete must be rejected."""
    sid = await _session_id(test_db, world)
    res = await async_client.post(
        f"{API}/{sid}/athletes/{world['athletes'][0].id}/scores",
        json={"scores": [{"material_id": str(world["material"].id), "score": 4}]},
        headers=world["coach_headers"],
    )
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "ATHLETE_NOT_CHECKED_IN"


@pytest.mark.asyncio
async def test_full_checkin_score_send_flow(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    a1, a2 = world["athletes"]
    headers = world["coach_headers"]

    for a in (a1, a2):
        res = await async_client.post(
            f"{API}/{sid}/athletes/{a.id}/checkin", json={"status": "hadir"}, headers=headers
        )
        assert res.status_code == 200, res.text

    # Not ready: coach has not absen masuk yet.
    send_attempt = await async_client.post(f"{API}/{sid}/send", headers=headers)
    assert send_attempt.status_code == 409
    assert send_attempt.json()["error"]["code"] in ("SESSION_NOT_READY", "COACH_NOT_CHECKED_IN")

    coach_in = await async_client.post(f"{API}/{sid}/coach/checkin", headers=headers)
    assert coach_in.status_code == 200, coach_in.text

    # Still not ready: scores are missing.
    send_attempt2 = await async_client.post(f"{API}/{sid}/send", headers=headers)
    assert send_attempt2.status_code == 409
    assert send_attempt2.json()["error"]["code"] == "SESSION_NOT_READY"
    assert send_attempt2.json()["error"]["details"], "missing reasons must be listed"

    for a in (a1, a2):
        res = await async_client.post(
            f"{API}/{sid}/athletes/{a.id}/scores",
            json={"scores": [{"material_id": str(world["material"].id), "score": 5}]},
            headers=headers,
        )
        assert res.status_code == 200, res.text

    sent = await async_client.post(f"{API}/{sid}/send", headers=headers)
    assert sent.status_code == 200, sent.text
    data = sent.json()["data"]
    assert data["status"] == "terkirim"
    assert data["sent_at"] is not None

    # Parents (is_self accounts here) got a notification.
    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == world["coach_user"].id))
    ).scalars().all()
    assert any("Laporan sesi latihan" in n.title for n in notif)


@pytest.mark.asyncio
async def test_edit_after_send_is_recorded_then_locked_after_24h_sabotage(async_client, test_db, world):
    """Sabotage 3: editing more than 24h after SEND must be refused (SESSION_LOCKED)."""
    sid = await _session_id(test_db, world)
    a1, a2 = world["athletes"]
    headers = world["coach_headers"]
    for a in (a1, a2):
        await async_client.post(f"{API}/{sid}/athletes/{a.id}/checkin", json={"status": "hadir"}, headers=headers)
    await async_client.post(f"{API}/{sid}/coach/checkin", headers=headers)
    for a in (a1, a2):
        await async_client.post(
            f"{API}/{sid}/athletes/{a.id}/scores",
            json={"scores": [{"material_id": str(world["material"].id), "score": 3}]},
            headers=headers,
        )
    sent = await async_client.post(f"{API}/{sid}/send", headers=headers)
    assert sent.status_code == 200, sent.text

    # Within the window: editing the note is allowed and recorded in session_events.
    edit = await async_client.patch(f"{API}/{sid}/note", json={"note": "Catatan setelah kirim"}, headers=headers)
    assert edit.status_code == 200, edit.text
    events = (await test_db.execute(select(SessionEvent).where(SessionEvent.session_id == sid))).scalars().all()
    assert any(e.kind == "note" for e in events)
    assert any(e.kind == "send" for e in events)

    # Past the 24h window: locked.
    future = service._now() + timedelta(hours=25)
    with patch.object(service, "_now", return_value=future):
        locked = await async_client.patch(
            f"{API}/{sid}/note", json={"note": "Terlambat"}, headers=headers
        )
    assert locked.status_code == 409
    assert locked.json()["error"]["code"] == "SESSION_LOCKED"


@pytest.mark.asyncio
async def test_diliburkan_requires_manage_permission_and_notifies(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    forbidden = await async_client.post(
        f"{API}/{sid}/diliburkan", json={"reason": "Hujan deras"}, headers=world["coach_headers"]
    )
    assert forbidden.status_code == 403, forbidden.text

    cancelled = await async_client.post(
        f"{API}/{sid}/diliburkan", json={"reason": "Hujan deras"}, headers=world["hc_headers"]
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["status"] == "diliburkan"

    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == world["coach_user"].id))
    ).scalars().all()
    assert any("diliburkan" in n.title.lower() for n in notif)

    again = await async_client.post(
        f"{API}/{sid}/diliburkan", json={"reason": "lagi"}, headers=world["hc_headers"]
    )
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_dashboard_reports_kpi_for_the_coach(async_client, test_db, world):
    res = await async_client.get(f"{API}/dashboard", headers=world["coach_headers"])
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["kpi"]["active_athletes"] == 2
    assert any(c["class_level_id"] == str(world["level"].id) for c in data["classes"])
    assert data["uji_level"]["available"] is False
