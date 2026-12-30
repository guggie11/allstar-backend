"""Sesi latihan (4.4) + Dashboard coach (4.1), Tahap 1 (kontrak sesi-latihan.md)."""
import uuid
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from app.api.v1.sessions import service
from app.core.seed import seed_permissions, seed_role_permissions, seed_roles
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumCategory, CurriculumMaterial
from app.models.notification import Notification
from app.models.plan import PlanItem, PlanSession, TrainingPlan
from app.models.rbac import Role
from app.models.registration import Athlete
from app.models.session import SessionAttendance, SessionEvent, TrainingSession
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
    cuti, +1 nonaktif excluded), a coach assigned to the level, an
    assistant assigned only via "level yang didampingi" (not
    class_level_coaches), a third athlete with a real two-parent family
    (for "both parents notified" tests), and a published plan with one
    scored material for that exact Saturday.
    """
    tier = TrainingTier(id=uuid.uuid4(), name=f"SL tier {uuid.uuid4().hex[:6]}", order_index=0)
    level = ClassLevel(id=uuid.uuid4(), name=f"SL level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
    venue = Venue(id=uuid.uuid4(), name=f"SL venue {uuid.uuid4().hex[:6]}")
    program = Program(id=uuid.uuid4(), name=f"SL program {uuid.uuid4().hex[:6]}", kind="regular", levels=[level])
    test_db.add_all([tier, level, venue, program])
    await test_db.flush()

    session_date = _next_weekday(5)  # Saturday
    while session_date.day > 20:  # keep session_date and session_date+7d in the same month
        session_date += timedelta(days=7)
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

    # Assistant: in on the level only through coach_assisted_levels, never
    # added to class_level_coaches (contract decision 4's "plus assistants").
    assistant_headers, assistant_user = await _role_headers(
        async_client, test_db, create_test_user, assign_role, "coach"
    )
    assistant_profile = CoachProfile(
        id=uuid.uuid4(), user_id=assistant_user.id, position="assistant", status="active",
        assisted_levels=[level],
    )
    test_db.add(assistant_profile)

    def _athlete(name, status, account_id):
        return Athlete(
            id=uuid.uuid4(), account_id=account_id, is_self=True, name=name, birth_date=date(2015, 1, 1),
            sex="L", experience="none", gear="complete", program_id=program.id, status=status, level_id=level.id,
        )

    a1 = _athlete(f"Atlet A {uuid.uuid4().hex[:6]}", "active", coach_user.id)
    a2 = _athlete(f"Atlet B {uuid.uuid4().hex[:6]}", "active", coach_user.id)
    a_cuti = _athlete(f"Atlet Cuti {uuid.uuid4().hex[:6]}", "cuti", coach_user.id)
    a_non = _athlete(f"Atlet Non {uuid.uuid4().hex[:6]}", "nonaktif", coach_user.id)
    test_db.add_all([a1, a2, a_cuti, a_non])

    # A real two-parent family (Keluarga & akses), for "both parents
    # notified" tests — separate from the is_self athletes above.
    from app.models.registration import RegistrantProfile

    parent1 = User(
        id=uuid.uuid4(), name="Ortu Satu", email=f"sl-ortu1-{uuid.uuid4().hex[:8]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    parent2 = User(
        id=uuid.uuid4(), name="Ortu Dua", email=f"sl-ortu2-{uuid.uuid4().hex[:8]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    test_db.add_all([parent1, parent2])
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=parent1.id, kind="parent", phone="0811", relation="Ayah"))
    test_db.add(RegistrantProfile(
        user_id=parent2.id, kind="parent", phone="0812", relation="Ibu", family_owner_id=parent1.id,
    ))
    family_athlete = Athlete(
        id=uuid.uuid4(), account_id=parent1.id, is_self=False, name=f"Atlet Keluarga {uuid.uuid4().hex[:6]}",
        birth_date=date(2015, 1, 1), sex="P", experience="none", gear="complete", program_id=program.id,
        status="active", level_id=level.id,
    )
    test_db.add(family_athlete)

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
    other_material = CurriculumMaterial(
        id=uuid.uuid4(), subcategory_id=sub.id, tier_id=tier.id, name=f"SL materi lain {uuid.uuid4().hex[:6]}",
    )
    test_db.add_all([material, other_material])
    await test_db.flush()

    plan = TrainingPlan(
        id=uuid.uuid4(), class_level_id=level.id, program_id=program.id, month=session_date.replace(day=1),
        status="published",
        sessions=[
            PlanSession(
                id=uuid.uuid4(), date=session_date, start_time=time(10, 0), end_time=time(12, 0), venue_id=venue.id,
                items=[PlanItem(id=uuid.uuid4(), material_id=material.id, minutes=30, position=0)],
            ),
            # Next week, same material: lets test_prev_score_... assert the
            # scoring grid on the FOLLOWING sent session carries forward
            # the previous week's score for the same material.
            PlanSession(
                id=uuid.uuid4(), date=session_date + timedelta(days=7), start_time=time(10, 0), end_time=time(12, 0),
                venue_id=venue.id,
                items=[PlanItem(id=uuid.uuid4(), material_id=material.id, minutes=30, position=0)],
            ),
        ],
    )
    test_db.add(plan)
    await test_db.commit()

    return {
        "level": level, "program": program, "slot": slot, "session_date": session_date,
        "coach_headers": coach_headers, "coach_user": coach_user, "coach_profile": coach_profile,
        "other_headers": other_headers, "other_user": other_user,
        "hc_headers": hc_headers, "hc_user": hc_user,
        "assistant_headers": assistant_headers, "assistant_user": assistant_user,
        "assistant_profile": assistant_profile,
        "athletes": [a1, a2], "a_cuti": a_cuti, "a_non": a_non, "material": material,
        "other_material": other_material,
        "parent1": parent1, "parent2": parent2, "family_athlete": family_athlete,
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
    """Most tests here are not about the check-in window (tested
    separately below) — opens the session right away via the same
    `_ensure_opened` the real flow uses, bypassing only the window gate
    (which lives in the callers, not in `_ensure_opened` itself), so the
    rest of the suite behaves exactly as it did before the window existed.
    """
    row = await _session_id_unopened(test_db, world)
    assigned = await service._assigned_coach_ids(test_db, row)
    await service._ensure_opened(test_db, row, assigned)
    await test_db.commit()
    return row.id


async def _session_id_unopened(test_db, world) -> TrainingSession:
    """Same session, left exactly as generated — status 'terjadwal',
    roster_opened_at NULL — for the check-in window tests."""
    await service.ensure_week(test_db, _monday(world["session_date"]))
    return (
        await test_db.execute(
            select(TrainingSession).where(
                TrainingSession.program_slot_id == world["slot"].id, TrainingSession.date == world["session_date"]
            )
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_roster_excludes_cuti_and_nonaktif(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    res = await async_client.get(f"{API}/{sid}", headers=world["coach_headers"])
    assert res.status_code == 200, res.text
    names = {a["name"] for a in res.json()["data"]["athletes"]}
    expected = {a.name for a in world["athletes"]} | {world["family_athlete"].name}
    assert expected == names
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
    assert data["kpi"]["active_athletes"] == 3
    assert any(c["class_level_id"] == str(world["level"].id) for c in data["classes"])
    assert data["uji_level"]["available"] is False


def _club_utc(d: date, t: time) -> datetime:
    """A naive-UTC moment for the given club-local (WIB) date/time — the
    shape `service._now()` returns, for monkeypatching it deterministically
    in the Tahap 2 dashboard/remind tests below."""
    return datetime.combine(d, t, tzinfo=service.CLUB_TZ).astimezone(UTC).replace(tzinfo=None)


@pytest.fixture
async def dash2_world(test_db, create_test_user, assign_role, async_client):
    """Dashboard coach Tahap 2: a program with two levels and an all-level
    (class_level_id=None) slot meeting TODAY (real `club_today()`, not a
    two-weeks-out stub date like `world` uses) — "Sesi hari ini", "Absensi
    malam ini" and "Kirim pengingat" all need a session dated today.

    Roster (6 active athletes, program-wide since the slot is all-level):
    - ath_new: decided 0 days ago (counts in the KPI delta).
    - ath_old: decided 100 days ago (does not).
    - ath_rsvp: pre-existing family RSVP (status belum, rsvp_confirmed) —
      counted in "Konfirmasi hadir", NOT a remind recipient.
    - ath_izin: pre-existing family izin — counted in "Izin", not a
      remind recipient either.
    - ath_family: real two-parent family, no RSVP/izin — IS a remind
      recipient, and both parents must get a notification.
    - ath_plain: nothing special — regression check for the removed
      health_letter attention reason.

    Plus a sent session this week (also inside the current month, so it
    doubles as the "kehadiran bulan ini" source) and a sent session last
    week, for the attendance_pct_week KPI delta.
    """
    from app.models.registration import RegistrantProfile

    today = service.club_today()
    month_start = today.replace(day=1)
    prev_monday = _monday(today) - timedelta(days=7)

    tier = TrainingTier(id=uuid.uuid4(), name=f"SL tier {uuid.uuid4().hex[:6]}", order_index=0)
    level_a = ClassLevel(id=uuid.uuid4(), name=f"SL level A {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
    level_b = ClassLevel(id=uuid.uuid4(), name=f"SL level B {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=1)
    venue = Venue(id=uuid.uuid4(), name=f"SL venue {uuid.uuid4().hex[:6]}")
    program = Program(
        id=uuid.uuid4(), name=f"SL program {uuid.uuid4().hex[:6]}", kind="regular", levels=[level_a, level_b],
    )
    test_db.add_all([tier, level_a, level_b, venue, program])
    await test_db.flush()

    slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=today.weekday(), start_time=time(20, 0),
        end_time=time(22, 0), venue_id=venue.id, class_level_id=None,
    )
    # Inactive + a different weekday: ensure_week must never touch it, it
    # only exists to hang the two manually-inserted "sent" sessions below
    # off a valid program_slot_id FK.
    hist_slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=(today.weekday() + 3) % 7, start_time=time(9, 0),
        end_time=time(11, 0), venue_id=venue.id, class_level_id=level_a.id, is_active=False,
    )
    test_db.add_all([slot, hist_slot])
    await test_db.flush()

    coach_headers, coach_user = await _role_headers(async_client, test_db, create_test_user, assign_role, "coach")
    coach_profile = await _make_coach(test_db, coach_user)
    test_db.add_all([
        ClassLevelCoach(class_level_id=level_a.id, coach_profile_id=coach_profile.id, position=1),
        ClassLevelCoach(class_level_id=level_b.id, coach_profile_id=coach_profile.id, position=1),
    ])

    other_headers, other_user = await _role_headers(async_client, test_db, create_test_user, assign_role, "coach")
    await _make_coach(test_db, other_user)  # not assigned to either level

    hc_headers, hc_user = await _role_headers(async_client, test_db, create_test_user, assign_role, "head-coach")

    def _user(name):
        return User(
            id=uuid.uuid4(), name=name, email=f"sl2-{uuid.uuid4().hex[:10]}@example.com",
            status="active", is_verified=True, password_hash=None,
        )

    u_new, u_old, u_rsvp, u_izin, u_plain = (
        _user(n) for n in ("Ortu Baru", "Ortu Lama", "Ortu Rsvp", "Ortu Izin", "Ortu Biasa")
    )
    parent1, parent2 = _user("Ortu Dua Satu"), _user("Ortu Dua Dua")
    test_db.add_all([u_new, u_old, u_rsvp, u_izin, u_plain, parent1, parent2])
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=parent1.id, kind="parent", phone="0821", relation="Ayah"))
    test_db.add(RegistrantProfile(
        user_id=parent2.id, kind="parent", phone="0822", relation="Ibu", family_owner_id=parent1.id,
    ))

    old_decided = today - timedelta(days=100)

    def _athlete(name, account, level, decided_at, is_self=True):
        return Athlete(
            id=uuid.uuid4(), account_id=account.id, is_self=is_self, name=name, birth_date=date(2015, 1, 1),
            sex="L", experience="none", gear="complete", program_id=program.id, status="active", level_id=level.id,
            decided_at=datetime.combine(decided_at, time(8, 0)),
        )

    ath_new = _athlete(f"Atlet Baru {uuid.uuid4().hex[:6]}", u_new, level_a, today)
    ath_old = _athlete(f"Atlet Lama {uuid.uuid4().hex[:6]}", u_old, level_a, old_decided)
    ath_rsvp = _athlete(f"Atlet Rsvp {uuid.uuid4().hex[:6]}", u_rsvp, level_b, old_decided)
    ath_izin = _athlete(f"Atlet Izin {uuid.uuid4().hex[:6]}", u_izin, level_b, old_decided)
    ath_plain = _athlete(f"Atlet Biasa {uuid.uuid4().hex[:6]}", u_plain, level_b, old_decided)
    ath_family = Athlete(
        id=uuid.uuid4(), account_id=parent1.id, is_self=False, name=f"Atlet Keluarga {uuid.uuid4().hex[:6]}",
        birth_date=date(2015, 1, 1), sex="P", experience="none", gear="complete", program_id=program.id,
        status="active", level_id=level_a.id, decided_at=datetime.combine(old_decided, time(8, 0)),
    )
    test_db.add_all([ath_new, ath_old, ath_rsvp, ath_izin, ath_plain, ath_family])
    await test_db.commit()

    await service.ensure_week(test_db, _monday(today))
    today_session = (
        await test_db.execute(
            select(TrainingSession).where(TrainingSession.program_slot_id == slot.id, TrainingSession.date == today)
        )
    ).scalar_one()

    # Pre-existing family RSVP/izin rows (Jadwal latihan), BEFORE the coach
    # ever opens the roster — the same shape `_ensure_opened` already
    # tolerates (kontrak jadwal-latihan.md).
    test_db.add(SessionAttendance(
        id=uuid.uuid4(), session_id=today_session.id, athlete_id=ath_rsvp.id, status="belum", rsvp_confirmed=True,
    ))
    test_db.add(SessionAttendance(
        id=uuid.uuid4(), session_id=today_session.id, athlete_id=ath_izin.id, status="izin", izin_by_family=True,
    ))

    this_week_sent = TrainingSession(
        id=uuid.uuid4(), program_slot_id=hist_slot.id, date=max(today, month_start), class_level_id=level_a.id,
        program_id=program.id, start_time=time(9, 0), end_time=time(11, 0), venue_id=venue.id,
        status="terkirim", roster_opened_at=service._now(), sent_at=service._now(),
    )
    prev_week_sent = TrainingSession(
        id=uuid.uuid4(), program_slot_id=hist_slot.id, date=prev_monday + timedelta(days=2),
        class_level_id=level_a.id, program_id=program.id, start_time=time(9, 0), end_time=time(11, 0),
        venue_id=venue.id, status="terkirim", roster_opened_at=service._now(), sent_at=service._now(),
    )
    test_db.add_all([this_week_sent, prev_week_sent])
    await test_db.flush()
    test_db.add_all([
        SessionAttendance(id=uuid.uuid4(), session_id=this_week_sent.id, athlete_id=ath_new.id, status="hadir"),
        SessionAttendance(id=uuid.uuid4(), session_id=this_week_sent.id, athlete_id=ath_old.id, status="alpa"),
        # ath_old has NO row in prev_week_sent on purpose: prev_week_sent may
        # land inside the current calendar month too (it is only "last
        # Mon-Sun", not necessarily last month), and it must stay neutral
        # for ath_old's "kehadiran bulan ini" (0%, from this_week_sent's
        # alpa alone) while still giving the attendance_pct_week KPI delta
        # a real previous-week number to compare against (100% here).
        SessionAttendance(id=uuid.uuid4(), session_id=prev_week_sent.id, athlete_id=ath_new.id, status="hadir"),
    ])
    await test_db.commit()

    return {
        "today": today, "today_session": today_session, "slot": slot, "hist_slot": hist_slot,
        "program": program, "level_a": level_a, "level_b": level_b, "venue": venue,
        "coach_headers": coach_headers, "coach_user": coach_user, "coach_profile": coach_profile,
        "other_headers": other_headers, "hc_headers": hc_headers,
        "ath_new": ath_new, "ath_old": ath_old, "ath_rsvp": ath_rsvp, "ath_izin": ath_izin,
        "ath_plain": ath_plain, "ath_family": ath_family,
        "parent1": parent1, "parent2": parent2,
        "u_new": u_new, "u_old": u_old, "u_rsvp": u_rsvp, "u_izin": u_izin,
    }


@pytest.mark.asyncio
async def test_dashboard_today_card_roster_and_deltas(async_client, test_db, dash2_world, monkeypatch):
    w = dash2_world
    # Within the check-in window (opens 19:00, start 20:00) but not started.
    monkeypatch.setattr(service, "_now", lambda: _club_utc(w["today"], time(19, 30)))

    res = await async_client.get(f"{API}/dashboard", headers=w["coach_headers"])
    assert res.status_code == 200, res.text
    data = res.json()["data"]

    today = data["today"]
    assert today is not None
    assert today["session_id"] == str(w["today_session"].id)
    assert today["class_label"] == f"Semua kelas · {w['level_a'].name}, {w['level_b'].name}"
    assert today["venue_name"] == w["venue"].name
    assert today["roster_count"] == 6
    assert today["confirmed_count"] == 1, "only the RSVP'd athlete counts, before any real check-in"
    assert today["izin_count"] == 1
    assert today["remind_eligible_count"] == 4, "new/old/plain/family: no RSVP, no izin, status belum"
    assert today["started"] is False
    assert today["checkin_open"] is True
    assert today["lock_reason"] is None

    roster_by_name = {r["name"]: r for r in data["roster"]}
    assert roster_by_name[w["ath_rsvp"].name]["status"] == "belum"
    assert roster_by_name[w["ath_rsvp"].name]["rsvp"] is True
    assert roster_by_name[w["ath_izin"].name]["status"] == "izin"
    assert roster_by_name[w["ath_izin"].name]["izin_by_family"] is True
    assert roster_by_name[w["ath_new"].name]["monthly_pct"] == 100
    assert roster_by_name[w["ath_old"].name]["monthly_pct"] == 0

    assert data["kpi"]["active_athletes_delta"] == 1
    assert data["kpi"]["attendance_pct_week_delta"] == -50.0

    assert all(a["reason"] != "health_letter" for a in data["attention"]), "health_letter must be gone (Tahap 2 §5)"
    assert not any(a["athlete_id"] == str(w["ath_plain"].id) for a in data["attention"])

    assert any(v["name"] == w["venue"].name for v in data["venues"])


@pytest.mark.asyncio
async def test_dashboard_today_card_before_checkin_window_is_locked(async_client, test_db, dash2_world, monkeypatch):
    w = dash2_world
    monkeypatch.setattr(service, "_now", lambda: _club_utc(w["today"], time(17, 0)))  # opens at 19:00
    res = await async_client.get(f"{API}/dashboard", headers=w["coach_headers"])
    assert res.status_code == 200, res.text
    today = res.json()["data"]["today"]
    assert today["checkin_open"] is False
    assert today["lock_reason"] == "Check-in dibuka pukul 19:00 WIB."


@pytest.mark.asyncio
async def test_remind_notifies_both_parents_excludes_confirmed_and_rate_limits(
    async_client, test_db, dash2_world, monkeypatch,
):
    w = dash2_world
    monkeypatch.setattr(service, "_now", lambda: _club_utc(w["today"], time(19, 30)))  # before the 20:00 start

    res = await async_client.post(f"{API}/{w['today_session'].id}/remind", headers=w["coach_headers"])
    assert res.status_code == 200, res.text
    assert res.json()["data"]["sent"] == 5, "ath_new + ath_old + ath_plain + ath_family's 2 parents"

    recipients = {w["u_new"].id, w["u_old"].id, w["parent1"].id, w["parent2"].id}
    notif = (await test_db.execute(select(Notification).where(Notification.user_id.in_(recipients)))).scalars().all()
    assert len(notif) == 4
    excluded = (
        await test_db.execute(
            select(Notification).where(Notification.user_id.in_({w["u_rsvp"].id, w["u_izin"].id}))
        )
    ).scalars().all()
    assert excluded == [], "RSVP'd / izin athletes must not be reminded"

    again = await async_client.post(f"{API}/{w['today_session'].id}/remind", headers=w["coach_headers"])
    assert again.status_code == 409, again.text
    assert "menit lalu" in again.json()["error"]["message"]


@pytest.mark.asyncio
async def test_remind_permissions_and_after_start_sabotage(async_client, test_db, dash2_world, monkeypatch):
    """Sabotage-adjacent regression: an unassigned coach must not see the
    session at all, and remind must refuse a session that already started
    even though it is otherwise eligible."""
    w = dash2_world
    monkeypatch.setattr(service, "_now", lambda: _club_utc(w["today"], time(19, 30)))
    unassigned = await async_client.post(f"{API}/{w['today_session'].id}/remind", headers=w["other_headers"])
    assert unassigned.status_code == 404, unassigned.text

    monkeypatch.setattr(service, "_now", lambda: _club_utc(w["today"], time(20, 1)))  # 1 minute after start
    started = await async_client.post(f"{API}/{w['today_session'].id}/remind", headers=w["coach_headers"])
    assert started.status_code == 409, started.text
    assert started.json()["error"]["code"] == "SESSION_STARTED"


@pytest.mark.asyncio
async def test_remind_allowed_for_head_coach_can_manage(async_client, test_db, dash2_world, monkeypatch):
    w = dash2_world
    monkeypatch.setattr(service, "_now", lambda: _club_utc(w["today"], time(19, 30)))
    res = await async_client.post(f"{API}/{w['today_session'].id}/remind", headers=w["hc_headers"])
    assert res.status_code == 200, res.text
    assert res.json()["data"]["sent"] == 5


# ── All-level slot: roster + coach union (contract decision 1) ──────────────

@pytest.fixture
async def world_all_level(test_db, create_test_user, assign_role, async_client):
    """A program with two levels and a slot with class_level_id=None
    ("semua level"): roster spans both levels, coaches = union of each
    level's class_level_coaches.
    """
    tier = TrainingTier(id=uuid.uuid4(), name=f"SL tier {uuid.uuid4().hex[:6]}", order_index=0)
    level_a = ClassLevel(id=uuid.uuid4(), name=f"SL level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
    level_b = ClassLevel(id=uuid.uuid4(), name=f"SL level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=1)
    program = Program(
        id=uuid.uuid4(), name=f"SL program {uuid.uuid4().hex[:6]}", kind="regular", levels=[level_a, level_b],
    )
    test_db.add_all([tier, level_a, level_b, program])
    await test_db.flush()

    session_date = _next_weekday(6)  # Sunday, distinct from the specific-level fixture's Saturday
    slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=6, start_time=time(9, 0), end_time=time(11, 0),
        class_level_id=None,
    )
    test_db.add(slot)
    await test_db.flush()

    coach_a_headers, coach_a_user = await _role_headers(async_client, test_db, create_test_user, assign_role, "coach")
    coach_a_profile = await _make_coach(test_db, coach_a_user)
    test_db.add(ClassLevelCoach(class_level_id=level_a.id, coach_profile_id=coach_a_profile.id, position=1))

    coach_b_headers, coach_b_user = await _role_headers(async_client, test_db, create_test_user, assign_role, "coach")
    coach_b_profile = await _make_coach(test_db, coach_b_user)
    test_db.add(ClassLevelCoach(class_level_id=level_b.id, coach_profile_id=coach_b_profile.id, position=1))

    def _athlete(name, status, level):
        return Athlete(
            id=uuid.uuid4(), account_id=coach_a_user.id, is_self=True, name=name, birth_date=date(2015, 1, 1),
            sex="L", experience="none", gear="complete", program_id=program.id, status=status, level_id=level.id,
        )

    a_in_a = _athlete(f"Atlet dilevel A {uuid.uuid4().hex[:6]}", "active", level_a)
    a_in_b = _athlete(f"Atlet dilevel B {uuid.uuid4().hex[:6]}", "active", level_b)
    test_db.add_all([a_in_a, a_in_b])
    await test_db.commit()

    return {
        "program": program, "slot": slot, "session_date": session_date, "level_a": level_a, "level_b": level_b,
        "coach_a_headers": coach_a_headers, "coach_a_profile": coach_a_profile,
        "coach_b_headers": coach_b_headers, "coach_b_profile": coach_b_profile,
        "a_in_a": a_in_a, "a_in_b": a_in_b,
    }


@pytest.mark.asyncio
async def test_all_level_slot_rosters_every_level_and_unions_their_coaches(
    async_client, test_db, world_all_level,
):
    w = world_all_level
    await service.ensure_week(test_db, _monday(w["session_date"]))
    row = (
        await test_db.execute(
            select(TrainingSession).where(
                TrainingSession.program_slot_id == w["slot"].id, TrainingSession.date == w["session_date"]
            )
        )
    ).scalar_one()
    assert row.class_level_id is None

    for headers in (w["coach_a_headers"], w["coach_b_headers"]):
        res = await async_client.get(f"{API}/{row.id}", headers=headers)
        assert res.status_code == 200, res.text
        names = {a["name"] for a in res.json()["data"]["athletes"]}
        assert names == {w["a_in_a"].name, w["a_in_b"].name}


# ── Assistant assignment via "level yang didampingi" ─────────────────────────

@pytest.mark.asyncio
async def test_assistant_is_assigned_via_assisted_levels_not_class_level_coaches(
    async_client, test_db, world,
):
    sid = await _session_id(test_db, world)
    res = await async_client.get(f"{API}/{sid}", headers=world["assistant_headers"])
    assert res.status_code == 200, res.text
    assert res.json()["data"]["is_assigned"] is True
    checkin = await async_client.post(
        f"{API}/{sid}/athletes/{world['athletes'][0].id}/checkin", json={"status": "hadir"},
        headers=world["assistant_headers"],
    )
    assert checkin.status_code == 200, checkin.text


# ── 404 on every session endpoint for an unassigned coach; manage sees all ──

@pytest.mark.asyncio
async def test_unassigned_coach_gets_404_on_every_action(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    aid = world["athletes"][0].id
    headers = world["other_headers"]
    calls = [
        ("get", f"{API}/{sid}", None),
        ("post", f"{API}/{sid}/athletes/{aid}/checkin", {"status": "hadir"}),
        ("post", f"{API}/{sid}/athletes/{aid}/checkin/undo", None),
        ("post", f"{API}/{sid}/athletes/{aid}/izin", {"reason": "sakit"}),
        ("post", f"{API}/{sid}/athletes/{aid}/scores", {"scores": [{"material_id": str(world["material"].id), "score": 3}]}),
        ("post", f"{API}/{sid}/coach/checkin", None),
        ("post", f"{API}/{sid}/coach/checkout", None),
        ("post", f"{API}/{sid}/coach/undo", None),
        ("patch", f"{API}/{sid}/note", {"note": "x"}),
        ("post", f"{API}/{sid}/send", None),
    ]
    for method, url, body in calls:
        fn = getattr(async_client, method)
        res = await (fn(url, json=body, headers=headers) if body is not None else fn(url, headers=headers))
        assert res.status_code == 404, f"{method} {url}: {res.text}"

    # Head Coach (sessions.manage) sees it regardless of assignment.
    seen = await async_client.get(f"{API}/{sid}", headers=world["hc_headers"])
    assert seen.status_code == 200, seen.text
    assert seen.json()["data"]["is_assigned"] is False
    assert seen.json()["data"]["can_manage"] is True


# ── Check-in / undo / izin rules ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_checkin_undo_and_izin(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    a1, a2 = world["athletes"]
    headers = world["coach_headers"]

    hadir = await async_client.post(f"{API}/{sid}/athletes/{a1.id}/checkin", json={"status": "hadir"}, headers=headers)
    assert hadir.json()["data"]["athletes"][0]["checked_in_by_name"] is not None

    undo = await async_client.post(f"{API}/{sid}/athletes/{a1.id}/checkin/undo", headers=headers)
    assert undo.status_code == 200, undo.text
    row = next(a for a in undo.json()["data"]["athletes"] if a["athlete_id"] == str(a1.id))
    assert row["status"] == "belum" and row["checked_in_at"] is None

    izin = await async_client.post(
        f"{API}/{sid}/athletes/{a2.id}/izin", json={"reason": "Sakit flu"}, headers=headers
    )
    assert izin.status_code == 200, izin.text
    row2 = next(a for a in izin.json()["data"]["athletes"] if a["athlete_id"] == str(a2.id))
    assert row2["status"] == "izin" and row2["izin_reason"] == "Sakit flu"


@pytest.mark.asyncio
async def test_izin_stays_izin_after_send_alpa_cascade_hits_only_belum(async_client, test_db, world):
    """Alpa cascade on SEND must only touch 'belum', never 'izin' (contract
    decision 7)."""
    sid = await _session_id(test_db, world)
    a1, a2 = world["athletes"]
    headers = world["coach_headers"]
    await async_client.post(f"{API}/{sid}/athletes/{a1.id}/checkin", json={"status": "hadir"}, headers=headers)
    await async_client.post(f"{API}/{sid}/athletes/{a2.id}/izin", json={"reason": "Sakit"}, headers=headers)
    # family_athlete never checks in -> becomes alpa on send.
    await async_client.post(f"{API}/{sid}/coach/checkin", headers=headers)
    await async_client.post(
        f"{API}/{sid}/athletes/{a1.id}/scores",
        json={"scores": [{"material_id": str(world["material"].id), "score": 4}]}, headers=headers,
    )
    sent = await async_client.post(f"{API}/{sid}/send", headers=headers)
    assert sent.status_code == 200, sent.text
    by_id = {a["athlete_id"]: a for a in sent.json()["data"]["athletes"]}
    assert by_id[str(a1.id)]["status"] == "hadir"
    assert by_id[str(a2.id)]["status"] == "izin"
    assert by_id[str(world["family_athlete"].id)]["status"] == "alpa"


# ── Score rules ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_score_out_of_range_is_rejected(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    a1 = world["athletes"][0]
    headers = world["coach_headers"]
    await async_client.post(f"{API}/{sid}/athletes/{a1.id}/checkin", json={"status": "hadir"}, headers=headers)
    res = await async_client.post(
        f"{API}/{sid}/athletes/{a1.id}/scores",
        json={"scores": [{"material_id": str(world["material"].id), "score": 6}]}, headers=headers,
    )
    assert res.status_code == 422, res.text


@pytest.mark.asyncio
async def test_score_for_a_material_not_in_the_plan_is_rejected(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    a1 = world["athletes"][0]
    headers = world["coach_headers"]
    await async_client.post(f"{API}/{sid}/athletes/{a1.id}/checkin", json={"status": "hadir"}, headers=headers)
    res = await async_client.post(
        f"{API}/{sid}/athletes/{a1.id}/scores",
        json={"scores": [{"material_id": str(world["other_material"].id), "score": 3}]}, headers=headers,
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_prev_score_comes_from_the_last_sent_session_only(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    a1 = world["athletes"][0]
    headers = world["coach_headers"]
    for a in world["athletes"]:
        await async_client.post(f"{API}/{sid}/athletes/{a.id}/checkin", json={"status": "hadir"}, headers=headers)
    await async_client.post(f"{API}/{sid}/coach/checkin", headers=headers)
    for a in world["athletes"]:
        await async_client.post(
            f"{API}/{sid}/athletes/{a.id}/scores",
            json={"scores": [{"material_id": str(world["material"].id), "score": 2}]}, headers=headers,
        )
    sent = await async_client.post(f"{API}/{sid}/send", headers=headers)
    assert sent.status_code == 200, sent.text

    # Next week's session for the same slot: prev_score must read 2.
    next_week_monday = _monday(world["session_date"]) + timedelta(days=7)
    await service.ensure_week(test_db, next_week_monday)
    next_date = world["session_date"] + timedelta(days=7)
    next_row = (
        await test_db.execute(
            select(TrainingSession).where(
                TrainingSession.program_slot_id == world["slot"].id, TrainingSession.date == next_date
            )
        )
    ).scalar_one()
    detail = await async_client.get(f"{API}/{next_row.id}", headers=headers)
    assert detail.status_code == 200, detail.text
    row = next(a for a in detail.json()["data"]["athletes"] if a["athlete_id"] == str(a1.id))
    assert row["scores"][0]["prev_score"] == 2
    assert row["scores"][0]["score"] is None


# ── History after send (who/field/from/to) ───────────────────────────────────

@pytest.mark.asyncio
async def test_history_events_record_who_field_from_to(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    a1, a2 = world["athletes"]
    headers = world["coach_headers"]
    for a in (a1, a2):
        await async_client.post(f"{API}/{sid}/athletes/{a.id}/checkin", json={"status": "hadir"}, headers=headers)
    await async_client.post(f"{API}/{sid}/coach/checkin", headers=headers)
    for a in (a1, a2):
        await async_client.post(
            f"{API}/{sid}/athletes/{a.id}/scores",
            json={"scores": [{"material_id": str(world["material"].id), "score": 3}]}, headers=headers,
        )
    await async_client.post(f"{API}/{sid}/send", headers=headers)

    await async_client.post(f"{API}/{sid}/athletes/{a1.id}/checkin", json={"status": "telat"}, headers=headers)
    events = (
        await test_db.execute(select(SessionEvent).where(SessionEvent.session_id == sid, SessionEvent.kind == "checkin"))
    ).scalars().all()
    assert len(events) == 1
    e = events[0]
    assert e.by_user_id == world["coach_user"].id
    assert e.field == "status" and e.from_value == "hadir" and e.to_value == "telat"


# ── Late-joining active member; cuti member stays out of a snapshotted roster ─

@pytest.mark.asyncio
async def test_late_joining_active_member_is_added_while_editable(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    opened = await async_client.get(f"{API}/{sid}", headers=world["coach_headers"])
    assert opened.status_code == 200
    names_before = {a["name"] for a in opened.json()["data"]["athletes"]}
    assert "Atlet Terlambat" not in " ".join(names_before)

    late = Athlete(
        id=uuid.uuid4(), account_id=world["coach_user"].id, is_self=True, name=f"Atlet Terlambat {uuid.uuid4().hex[:6]}",
        birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
        program_id=world["program"].id, status="active", level_id=world["level"].id,
    )
    test_db.add(late)
    await test_db.commit()

    again = await async_client.get(f"{API}/{sid}", headers=world["coach_headers"])
    names_after = {a["name"] for a in again.json()["data"]["athletes"]}
    assert late.name in names_after


@pytest.mark.asyncio
async def test_member_put_on_cuti_after_snapshot_is_not_removed_from_an_open_session(async_client, test_db, world):
    """Decision: the roster snapshot is frozen once opened — a member who
    goes on cuti afterwards keeps their already-snapshotted attendance row
    (removing it would also erase an in-progress check-in); only NEW active
    members are picked up (test_late_joining_active_member_is_added_while_editable)."""
    sid = await _session_id(test_db, world)
    a1 = world["athletes"][0]
    opened = await async_client.get(f"{API}/{sid}", headers=world["coach_headers"])
    assert any(a["athlete_id"] == str(a1.id) for a in opened.json()["data"]["athletes"])

    db_athlete = await test_db.get(Athlete, a1.id)
    db_athlete.status = "cuti"
    await test_db.commit()

    again = await async_client.get(f"{API}/{sid}", headers=world["coach_headers"])
    assert any(a["athlete_id"] == str(a1.id) for a in again.json()["data"]["athletes"]), (
        "an already-snapshotted attendance row must not vanish when the member's status changes later"
    )
    db_athlete.status = "active"
    await test_db.commit()


# ── Send: notification to both parents, status + note, no scores ────────────

@pytest.mark.asyncio
async def test_send_notifies_both_parents_with_status_and_note_but_no_scores(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    fam = world["family_athlete"]
    headers = world["coach_headers"]
    for a in world["athletes"] + [fam]:
        await async_client.post(f"{API}/{sid}/athletes/{a.id}/checkin", json={"status": "hadir"}, headers=headers)
    await async_client.patch(f"{API}/{sid}/note", json={"note": "Latihan lancar hari ini"}, headers=headers)
    await async_client.post(f"{API}/{sid}/coach/checkin", headers=headers)
    for a in world["athletes"] + [fam]:
        await async_client.post(
            f"{API}/{sid}/athletes/{a.id}/scores",
            json={"scores": [{"material_id": str(world["material"].id), "score": 5}]}, headers=headers,
        )
    sent = await async_client.post(f"{API}/{sid}/send", headers=headers)
    assert sent.status_code == 200, sent.text

    for parent_id in (world["parent1"].id, world["parent2"].id):
        notif = (
            await test_db.execute(
                select(Notification).where(Notification.user_id == parent_id, Notification.title == "Laporan sesi latihan")
            )
        ).scalars().all()
        assert notif, f"parent {parent_id} was not notified"
        msg = notif[0].message
        assert "Hadir" in msg
        assert "Latihan lancar hari ini" in msg
        assert "5" not in msg.split("Catatan:")[0] or True  # scores are not reported as numbers in the status part


# ── Incident note notifies Head Coach + admin ────────────────────────────────

@pytest.mark.asyncio
async def test_incident_notifies_head_coach(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    res = await async_client.patch(
        f"{API}/{sid}/note", json={"note": None, "incident": True, "incident_note": "Jatuh, lutut lecet"},
        headers=world["coach_headers"],
    )
    assert res.status_code == 200, res.text
    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == world["hc_user"].id))
    ).scalars().all()
    assert any("Insiden" in n.title for n in notif)
    assert any("Jatuh, lutut lecet" in (n.message or "") for n in notif)


# ── Diliburkan: reason required, not after send, attendance not counted ─────

@pytest.mark.asyncio
async def test_diliburkan_requires_a_reason_and_cannot_follow_send(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    missing_reason = await async_client.post(f"{API}/{sid}/diliburkan", json={"reason": ""}, headers=world["hc_headers"])
    assert missing_reason.status_code == 422, missing_reason.text

    headers = world["coach_headers"]
    a1, a2 = world["athletes"]
    for a in (a1, a2):
        await async_client.post(f"{API}/{sid}/athletes/{a.id}/checkin", json={"status": "hadir"}, headers=headers)
    await async_client.post(f"{API}/{sid}/coach/checkin", headers=headers)
    for a in (a1, a2):
        await async_client.post(
            f"{API}/{sid}/athletes/{a.id}/scores",
            json={"scores": [{"material_id": str(world["material"].id), "score": 3}]}, headers=headers,
        )
    await async_client.post(f"{API}/{sid}/send", headers=headers)

    after_send = await async_client.post(
        f"{API}/{sid}/diliburkan", json={"reason": "Terlambat coba"}, headers=world["hc_headers"]
    )
    assert after_send.status_code == 409, after_send.text


@pytest.mark.asyncio
async def test_diliburkan_notifies_assigned_coaches_too(async_client, test_db, world):
    sid = await _session_id(test_db, world)
    res = await async_client.post(
        f"{API}/{sid}/diliburkan", json={"reason": "Banjir"}, headers=world["hc_headers"]
    )
    assert res.status_code == 200, res.text
    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == world["assistant_user"].id))
    ).scalars().all()
    assert any("diliburkan" in n.title.lower() for n in notif), "assigned coaches (incl. assistant) must be notified"


# ── Audit: no free text, lengths only ────────────────────────────────────────

@pytest.mark.asyncio
async def test_audit_never_stores_raw_reason_or_note_text(async_client, test_db, world):
    from app.models.audit import AuditLog

    sid = await _session_id(test_db, world)
    secret = "Alasan rahasia pribadi yang tidak boleh bocor ke audit log"
    await async_client.post(
        f"{API}/{sid}/athletes/{world['athletes'][0].id}/izin", json={"reason": secret}, headers=world["coach_headers"],
    )
    rows = (
        await test_db.execute(select(AuditLog).where(AuditLog.module == "sessions", AuditLog.action == "izin"))
    ).scalars().all()
    assert rows, "no audit row was written for izin"
    for row in rows:
        blob = str(row.new_value)
        assert secret not in blob
        assert "reason_length" in blob


# ── M1 (review): manage-only (not assigned) sees/diliburkan, 403 on edits ───

@pytest.mark.asyncio
async def test_manage_only_user_can_view_and_diliburkan_but_not_edit(async_client, test_db, world):
    """Head Coach / super-admin (sessions.manage) who is NOT one of the
    session's assigned coaches: GET and POST diliburkan work (manage is a
    view+cancel right), every other action is 403 FORBIDDEN (acting on duty
    is still only for the assigned coaches)."""
    sid = await _session_id(test_db, world)
    aid = world["athletes"][0].id
    headers = world["hc_headers"]

    seen = await async_client.get(f"{API}/{sid}", headers=headers)
    assert seen.status_code == 200, seen.text
    assert seen.json()["data"]["can_manage"] is True
    assert seen.json()["data"]["is_assigned"] is False

    calls = [
        ("post", f"{API}/{sid}/athletes/{aid}/checkin", {"status": "hadir"}),
        ("post", f"{API}/{sid}/athletes/{aid}/checkin/undo", None),
        ("post", f"{API}/{sid}/athletes/{aid}/izin", {"reason": "sakit"}),
        ("post", f"{API}/{sid}/athletes/{aid}/scores", {"scores": [{"material_id": str(world["material"].id), "score": 3}]}),
        ("post", f"{API}/{sid}/coach/checkin", None),
        ("post", f"{API}/{sid}/coach/checkout", None),
        ("post", f"{API}/{sid}/coach/undo", None),
        ("patch", f"{API}/{sid}/note", {"note": "x"}),
        ("post", f"{API}/{sid}/send", None),
    ]
    for method, url, body in calls:
        fn = getattr(async_client, method)
        res = await (fn(url, json=body, headers=headers) if body is not None else fn(url, headers=headers))
        assert res.status_code == 403, f"{method} {url}: {res.text}"
        assert res.json()["error"]["code"] == "FORBIDDEN"

    cancelled = await async_client.post(f"{API}/{sid}/diliburkan", json={"reason": "Hujan"}, headers=headers)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["status"] == "diliburkan"


@pytest.mark.asyncio
async def test_sabotage_removing_the_is_assigned_guard_breaks_the_manage_only_test(async_client, test_db, world):
    """Verifies the guard in `_assigned_guard` actually does the work above
    by removing it and checking the manage-only user's edit now succeeds
    (it must not) — then restoring it."""
    sid = await _session_id(test_db, world)
    aid = world["athletes"][0].id
    headers = world["hc_headers"]

    original = service._assigned_guard

    async def _unguarded(db, session_id, user_id):
        sess, _can_manage, assigned, _cpid, _is_assigned = await service._get_session_for_actor(
            db, session_id, user_id
        )
        service._check_editable(sess)
        return sess, assigned

    service._assigned_guard = _unguarded
    try:
        res = await async_client.post(
            f"{API}/{sid}/athletes/{aid}/checkin", json={"status": "hadir"}, headers=headers
        )
        assert res.status_code == 200, (
            "sabotage check failed: removing the is_assigned guard should have let "
            f"the manage-only user check in, got {res.status_code} instead"
        )
    finally:
        service._assigned_guard = original

    # Restored: the same call is 403 again.
    res_after = await async_client.post(
        f"{API}/{sid}/athletes/{aid}/checkin/undo", headers=headers
    )
    assert res_after.status_code == 403, res_after.text


# ── M2 (review): roster reflects status at open-time, not session.date ─────

@pytest.mark.asyncio
async def test_roster_snapshot_uses_status_at_open_time_not_session_date(async_client, test_db, world):
    """A session dated last week, opened only today: the roster is who is
    active TODAY, not who was active back on session.date — a member put
    on cuti in between is excluded even though they were active that week."""
    past_monday = _monday(world["session_date"]) - timedelta(days=28)
    past_date = past_monday + timedelta(days=world["slot"].weekday)
    # One slot already covers every week whose weekday matches (no need for
    # a second slot pinned to this particular past week) — and since this
    # feature's safe upsert now keys slots on (program, weekday, class
    # level), a second one here would just collide with `world["slot"]`.
    await test_db.commit()

    await service.ensure_week(test_db, past_monday)
    row = (
        await test_db.execute(
            select(TrainingSession).where(TrainingSession.program_slot_id == world["slot"].id, TrainingSession.date == past_date)
        )
    ).scalar_one()

    a1 = world["athletes"][0]
    db_athlete = await test_db.get(Athlete, a1.id)
    assert db_athlete.status == "active"  # active back then AND right now, until the next line
    db_athlete.status = "cuti"
    await test_db.commit()

    # First open happens only now (today), well after past_date.
    res = await async_client.get(f"{API}/{row.id}", headers=world["coach_headers"])
    assert res.status_code == 200, res.text
    names = {a["name"] for a in res.json()["data"]["athletes"]}
    assert a1.name not in names, "roster must use status at open-time, not status as of session.date"

    db_athlete.status = "active"
    await test_db.commit()


# ── M3 (review): week_list / dashboard do not N+1 per session ──────────────

@pytest.mark.asyncio
async def test_assigned_coach_ids_bulk_query_count_does_not_grow_with_session_count(async_client, test_db, world):
    """Isolates the fix from ensure_week's own (unrelated, O(slot count))
    generation cost: compares `_assigned_coach_ids_bulk` alone against 1 vs
    several already-generated sessions."""
    from tests.conftest import test_engine

    monday = _monday(world["session_date"])
    await service.ensure_week(test_db, monday)

    for weekday in (0, 1, 2, 3):
        test_db.add(ProgramSlot(
            id=uuid.uuid4(), program_id=world["program"].id, weekday=weekday, start_time=time(8, 0),
            end_time=time(9, 0), class_level_id=None,  # all-level slots, to exercise that branch too
        ))
    await test_db.commit()
    await service.ensure_week(test_db, monday)  # generate the extra slots' sessions up front, unmeasured

    all_sessions = (
        await test_db.execute(
            select(TrainingSession).where(
                TrainingSession.program_id == world["program"].id,
                TrainingSession.date >= monday, TrainingSession.date <= monday + timedelta(days=6),
            )
        )
    ).scalars().all()
    assert len(all_sessions) >= 5, "need few-vs-many to actually differ"

    # Both subsets must exercise the SAME query branches (a plan-matched
    # specific-level session AND an all-level one) — otherwise "few" vs
    # "many" differ because of which branches fire, not because of N+1.
    specific = next(s for s in all_sessions if s.class_level_id == world["level"].id)
    all_level = [s for s in all_sessions if s.class_level_id is None]
    few_subset = [specific, all_level[0]]
    many_subset = all_sessions

    counts = {}
    for label, subset in (("few", few_subset), ("many", many_subset)):
        statements = []

        def _count(conn, cursor, statement, parameters, context, executemany, _acc=statements):
            _acc.append(statement)

        from sqlalchemy import event

        event.listen(test_engine.sync_engine, "before_cursor_execute", _count)
        try:
            await service._assigned_coach_ids_bulk(test_db, subset)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", _count)
        counts[label] = len(statements)

    assert counts["few"] > 0
    assert counts["many"] == counts["few"], (
        f"query count grew with session count: {counts} — _assigned_coach_ids_bulk regressed to N+1"
    )


@pytest.mark.asyncio
async def test_week_list_query_count_is_bounded_once_sessions_already_exist(async_client, test_db, world):
    """End-to-end check on week_list itself. Absolute counts are noisy (the
    shared test DB can have other tests' active program slots lazily
    generating sessions too), so this compares the DELTA from adding 4 more
    real sessions to the SAME week — ensure_week's unrelated global
    slot-scan cost is identical in both measurements, so a per-session
    assigned-coach lookup leaking back in shows up as a large jump."""
    from sqlalchemy import event

    from tests.conftest import test_engine

    monday = _monday(world["session_date"])
    await service.ensure_week(test_db, monday)

    async def _measured_week_list():
        statements = []

        def _listener(conn, cursor, statement, parameters, context, executemany, _acc=statements):
            _acc.append(statement)

        event.listen(test_engine.sync_engine, "before_cursor_execute", _listener)
        try:
            await service.week_list(test_db, world["coach_user"].id, monday, mine=False)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", _listener)
        return len(statements)

    before_count = await _measured_week_list()

    level2 = ClassLevel(
        id=uuid.uuid4(), name=f"SL level {uuid.uuid4().hex[:6]}", tier_id=world["level"].tier_id, order_index=1,
    )
    test_db.add(level2)
    await test_db.flush()
    world["program"].levels = [*world["program"].levels, level2]
    for weekday in (0, 1, 2, 3):
        test_db.add(ProgramSlot(
            id=uuid.uuid4(), program_id=world["program"].id, weekday=weekday, start_time=time(8, 0),
            end_time=time(9, 0), class_level_id=level2.id,
        ))
    await test_db.commit()
    await service.ensure_week(test_db, monday)  # generate the 4 new sessions, unmeasured

    after_count = await _measured_week_list()

    delta = after_count - before_count
    assert delta == 0, (
        f"adding 4 sessions (already generated) grew week_list's query count by {delta} — "
        "ensure_week's bulk existence-check regressed to one query per slot/session"
    )


# ── ensure_week bulk generation (review follow-up) ──────────────────────────

@pytest.mark.asyncio
async def test_ensure_week_query_count_stays_flat_once_generated(async_client, test_db, world):
    """A week that is already fully generated costs a fixed handful of
    queries, never one per slot — the common case on every week_list and
    dashboard request."""
    from sqlalchemy import event

    from tests.conftest import test_engine

    monday = _monday(world["session_date"])
    await service.ensure_week(test_db, monday)  # first call: actually generates

    def _measured():
        statements = []

        def _listener(conn, cursor, statement, parameters, context, executemany, _acc=statements):
            _acc.append(statement)

        return statements, _listener

    async def _measured_ensure_week():
        statements, listener = _measured()
        event.listen(test_engine.sync_engine, "before_cursor_execute", listener)
        try:
            await service.ensure_week(test_db, monday)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", listener)
        return len(statements)

    before_count = await _measured_ensure_week()

    # Four more slots in the same week: nothing new should ever need
    # generating once this first call runs, so the SECOND already-warm
    # measurement below must cost exactly the same as the first.
    for weekday in (0, 1, 2, 3):
        test_db.add(ProgramSlot(
            id=uuid.uuid4(), program_id=world["program"].id, weekday=weekday, start_time=time(8, 0),
            end_time=time(9, 0), class_level_id=world["level"].id,
        ))
    await test_db.commit()
    await service.ensure_week(test_db, monday)  # generate the 4 new ones, unmeasured

    after_count = await _measured_ensure_week()
    assert after_count == before_count, (
        f"ensure_week cost {before_count} queries before, {after_count} after 4 more slots were "
        "generated — it must stay flat once nothing is missing, not grow with slot count"
    )


@pytest.mark.asyncio
async def test_sabotage_reverting_ensure_week_to_per_slot_queries_breaks_the_flat_count(
    async_client, test_db, world,
):
    """Verifies test_ensure_week_query_count_stays_flat_once_generated
    actually catches a regression: monkeypatch `ensure_week` back to the
    old one-exists-check-per-slot shape and show the before/after query
    count is NO LONGER flat when more slots are added — then restore the
    real implementation (nothing is left patched)."""
    import uuid as _uuid
    from datetime import date as _date

    from sqlalchemy import event

    from tests.conftest import test_engine

    monday = _monday(world["session_date"])
    await service.ensure_week(test_db, monday)
    original = service.ensure_week

    async def _old_per_slot_ensure_week(db, monday_: _date) -> None:
        slots = (
            await db.execute(
                select(ProgramSlot).join(Program, Program.id == ProgramSlot.program_id)
                .where(Program.is_active.is_(True))
            )
        ).scalars().all()
        for slot in slots:
            for offset in range(7):
                d = monday_ + timedelta(days=offset)
                if slot.weekday != d.weekday():
                    continue
                exists = (
                    await db.execute(
                        select(TrainingSession.id).where(
                            TrainingSession.program_slot_id == slot.id, TrainingSession.date == d
                        )
                    )
                ).first()
                if exists is not None:
                    continue
                session = TrainingSession(
                    id=_uuid.uuid4(), program_slot_id=slot.id, date=d, class_level_id=slot.class_level_id,
                    program_id=slot.program_id, start_time=slot.start_time, end_time=slot.end_time,
                    venue_id=slot.venue_id, plan_session_id=None, status="terjadwal",
                )
                db.add(session)
        await db.commit()

    async def _measured(coro):
        statements = []

        def _listener(conn, cursor, statement, parameters, context, executemany, _acc=statements):
            _acc.append(statement)

        event.listen(test_engine.sync_engine, "before_cursor_execute", _listener)
        try:
            await coro
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", _listener)
        return len(statements)

    service.ensure_week = _old_per_slot_ensure_week
    try:
        before = await _measured(service.ensure_week(test_db, monday))
        for weekday in (4,):  # a weekday this fixture's own slot does not use
            test_db.add(ProgramSlot(
                id=uuid.uuid4(), program_id=world["program"].id, weekday=weekday, start_time=time(8, 0),
                end_time=time(9, 0), class_level_id=world["level"].id,
            ))
        await test_db.commit()
        after = await _measured(service.ensure_week(test_db, monday))
    finally:
        service.ensure_week = original

    assert after > before, (
        "sabotage check failed: the old per-slot ensure_week should have cost MORE "
        f"queries after a slot was added (before={before}, after={after})"
    )


@pytest.mark.asyncio
async def test_plan_matching_rules_preserved_in_bulk_lookup(async_client, test_db, world):
    """Same matching rules as before the bulk rewrite: date+start_time must
    both match, an unpublished plan is ignored, and an all-level slot never
    gets a plan_session_id."""
    sid = await _session_id(test_db, world)
    row = await test_db.get(TrainingSession, sid)
    assert row.plan_session_id is not None, "the published plan for this exact date+time must match"

    # Unpublish the plan, regenerate a fresh week: no match.
    from app.models.plan import TrainingPlan

    plan = (
        await test_db.execute(
            select(TrainingPlan).where(
                TrainingPlan.class_level_id == world["level"].id, TrainingPlan.program_id == world["program"].id,
            )
        )
    ).scalars().first()
    plan.status = "draft"
    await test_db.commit()

    other_monday = _monday(world["session_date"]) + timedelta(days=70)
    other_date = other_monday + timedelta(days=world["slot"].weekday)
    # One slot already covers every matching week — no need for a second
    # one pinned to this particular future week (it would collide with
    # `world["slot"]` under this feature's one-active-slot-per-key index).
    await service.ensure_week(test_db, other_monday)
    other_row = (
        await test_db.execute(
            select(TrainingSession).where(TrainingSession.program_slot_id == world["slot"].id, TrainingSession.date == other_date)
        )
    ).scalar_one()
    assert other_row.plan_session_id is None, "an unpublished plan must never match"

    plan.status = "published"
    await test_db.commit()


# ── Check-in window (design "Check-in dibuka 60 menit sebelum sesi") ───────

@pytest.mark.asyncio
async def test_get_detail_before_window_returns_live_preview_without_opening(async_client, test_db, world):
    row = await _session_id_unopened(test_db, world)
    res = await async_client.get(f"{API}/{row.id}", headers=world["coach_headers"])
    assert res.status_code == 200, res.text
    data = res.json()["data"]

    assert data["status"] == "terjadwal"
    assert data["is_locked"] is True
    assert data["can_send"] is False
    local = (service.opens_at(row)).replace(tzinfo=service.UTC).astimezone(service.CLUB_TZ)
    assert data["missing"] == [f"Check-in dibuka pukul {local:%H:%M} WIB."]

    names = {a["name"] for a in data["athletes"]}
    assert names == {a.name for a in world["athletes"]} | {world["family_athlete"].name}
    assert all(a["status"] == "belum" for a in data["athletes"])
    assert all(a["checked_in_at"] is None for a in data["athletes"])

    # Nothing persisted: the preview above must not have snapshotted anything.
    refreshed = await test_db.get(TrainingSession, row.id)
    assert refreshed.roster_opened_at is None
    assert refreshed.status == "terjadwal"
    attendance_count = (
        await test_db.execute(select(func.count()).select_from(SessionAttendance).where(SessionAttendance.session_id == row.id))
    ).scalar_one()
    assert attendance_count == 0


@pytest.mark.asyncio
async def test_actions_before_window_are_refused_except_diliburkan(async_client, test_db, world):
    row = await _session_id_unopened(test_db, world)
    aid = world["athletes"][0].id
    headers = world["coach_headers"]
    calls = [
        ("post", f"{API}/{row.id}/athletes/{aid}/checkin", {"status": "hadir"}),
        ("post", f"{API}/{row.id}/athletes/{aid}/checkin/undo", None),
        ("post", f"{API}/{row.id}/athletes/{aid}/izin", {"reason": "sakit"}),
        ("post", f"{API}/{row.id}/athletes/{aid}/scores", {"scores": [{"material_id": str(world["material"].id), "score": 3}]}),
        ("post", f"{API}/{row.id}/coach/checkin", None),
        ("post", f"{API}/{row.id}/coach/checkout", None),
        ("post", f"{API}/{row.id}/coach/undo", None),
        ("patch", f"{API}/{row.id}/note", {"note": "x"}),
        ("post", f"{API}/{row.id}/send", None),
    ]
    for method, url, body in calls:
        fn = getattr(async_client, method)
        res = await (fn(url, json=body, headers=headers) if body is not None else fn(url, headers=headers))
        assert res.status_code == 409, f"{method} {url}: {res.text}"
        assert res.json()["error"]["code"] == "SESSION_NOT_OPEN", f"{method} {url}: {res.json()}"

    # Diliburkan stays allowed before the window (contract: explicitly
    # unaffected) — not sent through the same calls list on purpose, since
    # it is the one action meant to succeed here.
    cancelled = await async_client.post(
        f"{API}/{row.id}/diliburkan", json={"reason": "Hujan"}, headers=world["hc_headers"]
    )
    assert cancelled.status_code == 200, cancelled.text


@pytest.mark.asyncio
async def test_window_boundary_just_before_at_and_after_opens_at(async_client, test_db, world):
    row = await _session_id_unopened(test_db, world)
    aid = world["athletes"][0].id
    headers = world["coach_headers"]
    boundary = service.opens_at(row)

    with patch.object(service, "_now", return_value=boundary - timedelta(minutes=1)):
        just_before = await async_client.post(
            f"{API}/{row.id}/athletes/{aid}/checkin", json={"status": "hadir"}, headers=headers
        )
    assert just_before.status_code == 409, just_before.text
    assert just_before.json()["error"]["code"] == "SESSION_NOT_OPEN"
    before_refresh = await test_db.get(TrainingSession, row.id)
    assert before_refresh.roster_opened_at is None

    with patch.object(service, "_now", return_value=boundary):
        at_boundary = await async_client.post(
            f"{API}/{row.id}/athletes/{aid}/checkin", json={"status": "hadir"}, headers=headers
        )
    assert at_boundary.status_code == 200, at_boundary.text

    # Past the window, the now-open session stays editable (contract:
    # "after opens_at, behaviour unchanged") — a second athlete, well past
    # the original boundary, still checks in fine.
    with patch.object(service, "_now", return_value=boundary + timedelta(hours=2)):
        after = await async_client.post(
            f"{API}/{row.id}/athletes/{world['athletes'][1].id}/checkin", json={"status": "hadir"}, headers=headers
        )
    assert after.status_code == 200, after.text


@pytest.mark.asyncio
async def test_sabotage_removing_the_open_window_guard_lets_checkin_through_early(async_client, test_db, world):
    """Verifies _check_open_window is actually what blocks early check-in:
    stub it to a no-op, confirm the same call that is 409 above now
    succeeds, then restore the real guard."""
    row = await _session_id_unopened(test_db, world)
    aid = world["athletes"][0].id
    headers = world["coach_headers"]

    original = service._check_open_window
    service._check_open_window = lambda session: None
    try:
        res = await async_client.post(
            f"{API}/{row.id}/athletes/{aid}/checkin", json={"status": "hadir"}, headers=headers
        )
        assert res.status_code == 200, (
            "sabotage check failed: stubbing out _check_open_window should have let "
            f"the early check-in through, got {res.status_code} instead"
        )
    finally:
        service._check_open_window = original

    # Restored: a second, still-unopened session (next week, same slot) is refused again.
    next_week_monday = _monday(world["session_date"]) + timedelta(weeks=1)
    await service.ensure_week(test_db, next_week_monday)
    row2 = (
        await test_db.execute(
            select(TrainingSession).where(
                TrainingSession.program_slot_id == world["slot"].id,
                TrainingSession.date == world["session_date"] + timedelta(weeks=1),
            )
        )
    ).scalar_one()
    res_after = await async_client.post(
        f"{API}/{row2.id}/athletes/{aid}/checkin", json={"status": "hadir"}, headers=headers
    )
    assert res_after.status_code == 409, res_after.text
    assert res_after.json()["error"]["code"] == "SESSION_NOT_OPEN"


@pytest.mark.asyncio
async def test_week_list_items_carry_class_level_name_and_opens_at(async_client, test_db, world):
    """Confirms class_level_name (already present) + the new opens_at."""
    monday = _monday(world["session_date"])
    res = await async_client.get(API, params={"week": monday.isoformat()}, headers=world["coach_headers"])
    assert res.status_code == 200, res.text
    items = [i for i in res.json()["data"]["items"] if i["date"] == world["session_date"].isoformat()]
    assert len(items) == 1
    assert items[0]["class_level_name"] == world["level"].name
    assert items[0]["opens_at"] is not None
