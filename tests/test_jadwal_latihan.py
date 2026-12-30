"""Jadwal latihan (3.2) — orang tua/atlet (kontrak jadwal-latihan.md)."""
import uuid
from datetime import date, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app.api.v1.registration.service import club_today
from app.core.seed import seed_permissions, seed_role_permissions, seed_roles
from app.models.coach import CoachProfile
from app.models.notification import Notification
from app.models.rbac import Role
from app.models.registration import Athlete, RegistrantProfile
from app.models.session import SessionAttendance, TrainingSession
from app.models.training import (
    ClassLevel,
    ClassLevelCoach,
    Program,
    ProgramSlot,
    TrainingTier,
    Venue,
)
from app.models.user import User

API = "/api/v1/family"
CLUB_TZ = ZoneInfo("Asia/Jakarta")
PASSWORD = "Str0ng@Pass1"


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("jl-%@example.com"))))]
    athletes = [a for a, in (await test_db.execute(select(Athlete.id).where(Athlete.account_id.in_(users))))]
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("JL program %"))))]
    levels = [lv for lv, in (await test_db.execute(select(ClassLevel.id).where(ClassLevel.name.like("JL level %"))))]
    tiers = [t for t, in (await test_db.execute(select(TrainingTier.id).where(TrainingTier.name.like("JL tier %"))))]
    venues = [v for v, in (await test_db.execute(select(Venue.id).where(Venue.name.like("JL venue %"))))]
    slots = [s for s, in (await test_db.execute(select(ProgramSlot.id).where(ProgramSlot.program_id.in_(progs))))]
    sessions = [
        s for s, in (await test_db.execute(select(TrainingSession.id).where(TrainingSession.program_slot_id.in_(slots))))
    ]
    await test_db.execute(delete(SessionAttendance).where(SessionAttendance.session_id.in_(sessions)))
    await test_db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await test_db.execute(delete(TrainingSession).where(TrainingSession.id.in_(sessions)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(ClassLevelCoach).where(ClassLevelCoach.class_level_id.in_(levels)))
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(slots)))
    for prog in (await test_db.execute(select(Program).where(Program.id.in_(progs)))).scalars():
        prog.levels = []
        await test_db.delete(prog)
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id.in_(levels)))
    await test_db.execute(delete(TrainingTier).where(TrainingTier.id.in_(tiers)))
    await test_db.execute(delete(Venue).where(Venue.id.in_(venues)))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    await test_db.commit()


def _future_saturday() -> date:
    base = date.today() + timedelta(days=21)
    return base + timedelta(days=(5 - base.weekday()) % 7)


async def _coach(async_client, test_db, create_test_user, assign_role) -> tuple[dict, User, CoachProfile]:
    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)
    role = (await test_db.execute(select(Role).where(Role.slug == "coach"))).scalar_one()
    email = f"jl-coach-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email, password=PASSWORD)
    await assign_role(user, role)
    res = await async_client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    headers = {"Authorization": f"Bearer {res.json()['data']['access_token']}"}
    profile = CoachProfile(id=uuid.uuid4(), user_id=user.id, position="coach", status="active")
    test_db.add(profile)
    await test_db.commit()
    await test_db.refresh(profile)
    return headers, user, profile


async def _parent(async_client, test_db, create_test_user, auth_headers, program_id, level_id, *, status="active"):
    email = f"jl-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email)
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Atlet JL {uuid.uuid4().hex[:6]}",
        birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete", program_id=program_id,
        status=status, level_id=level_id, reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}",
    )
    test_db.add(athlete)
    await test_db.commit()
    await test_db.refresh(athlete)
    headers = auth_headers(user)
    csrf = uuid.uuid4().hex
    async_client.cookies.set("csrf_token", csrf)
    headers["X-CSRF-Token"] = csrf
    # Two parents created against the SAME shared async_client overwrite
    # each other's cookie-jar csrf_token; pin it explicitly per headers dict
    # (same fix as test_sessions.py's _role_headers).
    headers["Cookie"] = f"csrf_token={csrf}"
    return user, athlete, headers


@pytest.fixture
async def world(test_db, create_test_user, assign_role, auth_headers, async_client):
    """One level/program/Saturday slot, one coach assigned to the level, a
    parent with one active athlete at that program/level (session is FAR
    enough in the future that `can_act` is always true unless the test
    moves it), and a second family's athlete (for access/IDOR tests).
    """
    tier = TrainingTier(id=uuid.uuid4(), name=f"JL tier {uuid.uuid4().hex[:6]}", order_index=0)
    level = ClassLevel(id=uuid.uuid4(), name=f"JL level {uuid.uuid4().hex[:6]}", tier_id=tier.id, order_index=0)
    venue = Venue(id=uuid.uuid4(), name=f"JL venue {uuid.uuid4().hex[:6]}")
    program = Program(id=uuid.uuid4(), name=f"JL program {uuid.uuid4().hex[:6]}", kind="regular", levels=[level])
    test_db.add_all([tier, level, venue, program])
    await test_db.flush()

    session_date = _future_saturday()
    slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=5, start_time=time(10, 0), end_time=time(12, 0),
        venue_id=venue.id, class_level_id=level.id,
    )
    test_db.add(slot)
    await test_db.flush()

    coach_headers, coach_user, coach_profile = await _coach(async_client, test_db, create_test_user, assign_role)
    test_db.add(ClassLevelCoach(class_level_id=level.id, coach_profile_id=coach_profile.id, position=1))
    await test_db.commit()

    parent, athlete, parent_headers = await _parent(
        async_client, test_db, create_test_user, auth_headers, program.id, level.id,
    )
    other_parent, other_athlete, other_headers = await _parent(
        async_client, test_db, create_test_user, auth_headers, program.id, level.id,
    )

    session = TrainingSession(
        id=uuid.uuid4(), program_slot_id=slot.id, date=session_date, class_level_id=level.id,
        program_id=program.id, start_time=slot.start_time, end_time=slot.end_time, venue_id=venue.id,
        status="terjadwal",
    )
    test_db.add(session)
    await test_db.commit()
    await test_db.refresh(session)

    return {
        "program": program, "level": level, "slot": slot, "session": session, "session_date": session_date,
        "coach_headers": coach_headers, "coach_user": coach_user, "coach_profile": coach_profile,
        "parent": parent, "athlete": athlete, "parent_headers": parent_headers,
        "other_parent": other_parent, "other_athlete": other_athlete, "other_headers": other_headers,
    }


def _url(athlete_id, session_id, action):
    return f"{API}/athletes/{athlete_id}/sessions/{session_id}/{action}"


# ── Roster rule ──────────────────────────────────────────────────────────────

async def test_schedule_lists_the_session_for_the_right_athlete(async_client, world):
    w = world
    res = await async_client.get(
        f"{API}/schedule", params={"from": w["session_date"], "to": w["session_date"]},
        headers=w["parent_headers"],
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert [a["athlete_id"] for a in data["athletes"]] == [str(w["athlete"].id)]
    assert [s["session_id"] for s in data["sessions"]] == [str(w["session"].id)]
    assert data["sessions"][0]["my_status"] == "none"
    assert data["sessions"][0]["can_act"] is True


async def test_all_level_session_appears_for_every_level(async_client, test_db, world):
    """A session with class_level_id=NULL ("semua level") is in roster for
    any active athlete of the program, regardless of level (same rule as
    sessions.service._roster)."""
    w = world
    all_level_session = TrainingSession(
        id=uuid.uuid4(), program_slot_id=w["slot"].id, date=w["session_date"] + timedelta(days=1),
        class_level_id=None, program_id=w["program"].id, start_time=time(8, 0), end_time=time(9, 0),
        venue_id=None, status="terjadwal",
    )
    test_db.add(all_level_session)
    await test_db.commit()
    res = await async_client.get(
        f"{API}/schedule",
        params={"from": w["session_date"], "to": w["session_date"] + timedelta(days=1)},
        headers=w["parent_headers"],
    )
    ids = {s["session_id"] for s in res.json()["data"]["sessions"]}
    assert str(all_level_session.id) in ids


async def test_a_different_level_session_is_not_in_the_roster(async_client, test_db, world):
    w = world
    other_level = ClassLevel(id=uuid.uuid4(), name=f"JL level {uuid.uuid4().hex[:6]}", tier_id=uuid.uuid4(), order_index=1)
    # A level with no tier FK would fail; reuse an ad-hoc tier instead.
    from app.models.training import TrainingTier

    tier2 = TrainingTier(id=uuid.uuid4(), name=f"JL tier {uuid.uuid4().hex[:6]}", order_index=1)
    test_db.add(tier2)
    await test_db.flush()
    other_level.tier_id = tier2.id
    test_db.add(other_level)
    await test_db.flush()
    other_slot = ProgramSlot(
        id=uuid.uuid4(), program_id=w["program"].id, weekday=w["slot"].weekday, start_time=time(14, 0),
        end_time=time(15, 0), venue_id=None, class_level_id=other_level.id,
    )
    test_db.add(other_slot)
    await test_db.flush()
    other_session = TrainingSession(
        id=uuid.uuid4(), program_slot_id=other_slot.id, date=w["session_date"], class_level_id=other_level.id,
        program_id=w["program"].id, start_time=time(14, 0), end_time=time(15, 0), venue_id=None, status="terjadwal",
    )
    test_db.add(other_session)
    await test_db.commit()
    res = await async_client.get(
        f"{API}/schedule", params={"from": w["session_date"], "to": w["session_date"]},
        headers=w["parent_headers"],
    )
    ids = {s["session_id"] for s in res.json()["data"]["sessions"]}
    assert str(other_session.id) not in ids
    await test_db.execute(delete(TrainingSession).where(TrainingSession.id == other_session.id))
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id == other_slot.id))
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id == other_level.id))
    await test_db.execute(delete(TrainingTier).where(TrainingTier.id == tier2.id))
    await test_db.commit()


# ── Access / IDOR ────────────────────────────────────────────────────────────

async def test_another_familys_athlete_is_not_found(async_client, world):
    w = world
    res = await async_client.get(
        f"{API}/athletes/{w['other_athlete'].id}/attendance", headers=w["parent_headers"],
    )
    assert res.status_code == 404


async def test_a_session_not_in_the_athletes_roster_is_not_found(async_client, test_db, world):
    w = world
    foreign_program = Program(id=uuid.uuid4(), name=f"JL program {uuid.uuid4().hex[:6]}", kind="regular")
    test_db.add(foreign_program)
    await test_db.flush()
    foreign_slot = ProgramSlot(
        id=uuid.uuid4(), program_id=foreign_program.id, weekday=w["slot"].weekday, start_time=time(9, 0),
        end_time=time(10, 0), venue_id=None, class_level_id=None,
    )
    test_db.add(foreign_slot)
    await test_db.flush()
    foreign_session = TrainingSession(
        id=uuid.uuid4(), program_slot_id=foreign_slot.id, date=w["session_date"], class_level_id=None,
        program_id=foreign_program.id, start_time=time(9, 0), end_time=time(10, 0), venue_id=None,
        status="terjadwal",
    )
    test_db.add(foreign_session)
    await test_db.commit()
    res = await async_client.post(
        _url(w["athlete"].id, foreign_session.id, "confirm"), headers=w["parent_headers"],
    )
    assert res.status_code == 404
    await test_db.execute(delete(TrainingSession).where(TrainingSession.id == foreign_session.id))
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id == foreign_slot.id))
    await test_db.execute(delete(Program).where(Program.id == foreign_program.id))
    await test_db.commit()


async def test_confirming_on_someone_elses_athlete_is_not_found(async_client, world):
    w = world
    res = await async_client.post(
        _url(w["other_athlete"].id, w["session"].id, "confirm"), headers=w["parent_headers"],
    )
    assert res.status_code == 404


# ── Konfirmasi hadir (RSVP) ──────────────────────────────────────────────────

async def test_confirm_sets_konfirmasi_and_is_not_counted_as_attendance(async_client, test_db, world):
    w = world
    res = await async_client.post(_url(w["athlete"].id, w["session"].id, "confirm"), headers=w["parent_headers"])
    assert res.status_code == 200, res.text
    assert res.json()["data"]["my_status"] == "konfirmasi"

    att = (
        await test_db.execute(
            select(SessionAttendance).where(
                SessionAttendance.session_id == w["session"].id, SessionAttendance.athlete_id == w["athlete"].id,
            )
        )
    ).scalar_one()
    assert att.rsvp_confirmed is True
    # RSVP is information only: it never marks attendance itself.
    assert att.status == "belum"

    res = await async_client.delete(_url(w["athlete"].id, w["session"].id, "confirm"), headers=w["parent_headers"])
    assert res.status_code == 200
    assert res.json()["data"]["my_status"] == "none"


# ── Izin ─────────────────────────────────────────────────────────────────────

async def test_izin_before_start_succeeds_and_notifies_the_coach(async_client, test_db, world):
    w = world
    res = await async_client.post(
        _url(w["athlete"].id, w["session"].id, "izin"), headers=w["parent_headers"],
        json={"reason": "sakit", "note": "demam sejak kemarin"},
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["my_status"] == "izin"
    assert data["izin_reason"] == "Sakit: demam sejak kemarin"

    note = (
        await test_db.execute(select(Notification).where(Notification.user_id == w["coach_user"].id))
    ).scalars().all()
    assert any("Izin" in n.title for n in note)


async def test_izin_after_start_is_refused(async_client, test_db, world):
    w = world
    w["session"].status = "berlangsung"
    w["session"].date = club_today()
    w["session"].start_time = time(0, 0)
    await test_db.commit()
    res = await async_client.post(
        _url(w["athlete"].id, w["session"].id, "izin"), headers=w["parent_headers"], json={"reason": "sakit"},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SESSION_STARTED"


async def test_izin_cannot_override_a_coach_recorded_status(async_client, test_db, world):
    w = world
    att = SessionAttendance(
        id=uuid.uuid4(), session_id=w["session"].id, athlete_id=w["athlete"].id, status="hadir",
    )
    test_db.add(att)
    await test_db.commit()
    res = await async_client.post(
        _url(w["athlete"].id, w["session"].id, "izin"), headers=w["parent_headers"], json={"reason": "sakit"},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ATTENDANCE_RECORDED"


async def test_izin_cannot_override_a_coachs_own_izin(async_client, test_db, world):
    w = world
    att = SessionAttendance(
        id=uuid.uuid4(), session_id=w["session"].id, athlete_id=w["athlete"].id, status="izin",
        izin_reason="Dari coach", izin_by_family=False,
    )
    test_db.add(att)
    await test_db.commit()
    res = await async_client.post(
        _url(w["athlete"].id, w["session"].id, "izin"), headers=w["parent_headers"], json={"reason": "sakit"},
    )
    assert res.status_code == 409


async def test_family_can_cancel_its_own_izin_but_not_a_coachs(async_client, test_db, world):
    w = world
    res = await async_client.post(
        _url(w["athlete"].id, w["session"].id, "izin"), headers=w["parent_headers"], json={"reason": "lainnya"},
    )
    assert res.status_code == 200
    res = await async_client.delete(_url(w["athlete"].id, w["session"].id, "izin"), headers=w["parent_headers"])
    assert res.status_code == 200
    assert res.json()["data"]["my_status"] == "none"

    att = (
        await test_db.execute(
            select(SessionAttendance).where(
                SessionAttendance.session_id == w["session"].id, SessionAttendance.athlete_id == w["athlete"].id,
            )
        )
    ).scalar_one()
    att.status = "izin"
    att.izin_by_family = False
    await test_db.commit()
    res = await async_client.delete(_url(w["athlete"].id, w["session"].id, "izin"), headers=w["parent_headers"])
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CANNOT_CANCEL"


# ── Coach roster shows RSVP/izin ─────────────────────────────────────────────

async def test_coach_session_detail_shows_family_rsvp_and_izin(async_client, test_db, world):
    w = world
    await async_client.post(_url(w["athlete"].id, w["session"].id, "confirm"), headers=w["parent_headers"])
    res = await async_client.get(f"/api/v1/sessions/{w['session'].id}", headers=w["coach_headers"])
    assert res.status_code == 200, res.text
    row = next(a for a in res.json()["data"]["athletes"] if a["athlete_id"] == str(w["athlete"].id))
    assert row["rsvp"] is True
    assert row["izin_by_family"] is False

    await async_client.delete(_url(w["athlete"].id, w["session"].id, "confirm"), headers=w["parent_headers"])
    await async_client.post(
        _url(w["athlete"].id, w["session"].id, "izin"), headers=w["parent_headers"], json={"reason": "sekolah"},
    )
    res = await async_client.get(f"/api/v1/sessions/{w['session'].id}", headers=w["coach_headers"])
    row = next(a for a in res.json()["data"]["athletes"] if a["athlete_id"] == str(w["athlete"].id))
    assert row["status"] == "izin"
    assert row["izin_by_family"] is True
    assert row["izin_reason"] == "Sekolah / ujian"


# ── Riwayat kehadiran ────────────────────────────────────────────────────────

async def test_coach_opening_the_roster_after_a_family_rsvp_and_izin_does_not_crash(async_client, test_db, world):
    """Review finding: the family may create attendance rows (RSVP / izin)
    before the coach opens the roster; opening must not insert a duplicate
    (uq_session_attendance_session_athlete) and must keep the family data."""
    from app.api.v1.sessions.service import _ensure_opened

    w = world
    res = await async_client.post(_url(w["athlete"].id, w["session"].id, "confirm"), headers=w["parent_headers"])
    assert res.status_code == 200, res.text

    session = await test_db.get(TrainingSession, w["session"].id)
    await test_db.refresh(session)
    assert session.roster_opened_at is None
    await _ensure_opened(test_db, session, set())
    await test_db.commit()

    rows = (
        await test_db.execute(select(SessionAttendance).where(SessionAttendance.session_id == session.id))
    ).scalars().all()
    mine = [r for r in rows if r.athlete_id == w["athlete"].id]
    assert len(mine) == 1
    assert mine[0].rsvp_confirmed is True
    assert mine[0].status == "belum"
    assert session.roster_opened_at is not None


async def test_attendance_excludes_izin_and_counts_hadir_telat_alpa(async_client, test_db, world):
    w = world
    today = club_today()
    dates_statuses = [
        (today - timedelta(days=3), "hadir"), (today - timedelta(days=10), "telat"),
        (today - timedelta(days=17), "izin"), (today - timedelta(days=24), "alpa"),
    ]
    for d, status in dates_statuses:
        sess = TrainingSession(
            id=uuid.uuid4(), program_slot_id=w["slot"].id, date=d, class_level_id=w["level"].id,
            program_id=w["program"].id, start_time=time(10, 0), end_time=time(12, 0), venue_id=None,
            status="terkirim",
        )
        test_db.add(sess)
        await test_db.flush()
        test_db.add(SessionAttendance(id=uuid.uuid4(), session_id=sess.id, athlete_id=w["athlete"].id, status=status))
    # Future session, should never be counted even if somehow sent.
    future_sess = TrainingSession(
        id=uuid.uuid4(), program_slot_id=w["slot"].id, date=today + timedelta(days=5), class_level_id=w["level"].id,
        program_id=w["program"].id, start_time=time(10, 0), end_time=time(12, 0), venue_id=None, status="terjadwal",
    )
    test_db.add(future_sess)
    await test_db.flush()
    test_db.add(SessionAttendance(id=uuid.uuid4(), session_id=future_sess.id, athlete_id=w["athlete"].id, status="hadir"))
    await test_db.commit()

    res = await async_client.get(f"{API}/athletes/{w['athlete'].id}/attendance", headers=w["parent_headers"])
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["hadir"] == 2  # hadir + telat
    assert data["izin"] == 1
    assert data["alpa"] == 1
    assert data["total"] == 3  # excludes izin
    assert data["pct"] == round(2 / 3 * 100)
    assert data["meets_level_req"] is (data["pct"] >= 80)


async def test_a_diliburkan_session_never_counts(async_client, test_db, world):
    w = world
    today = club_today()
    sess = TrainingSession(
        id=uuid.uuid4(), program_slot_id=w["slot"].id, date=today - timedelta(days=3), class_level_id=w["level"].id,
        program_id=w["program"].id, start_time=time(10, 0), end_time=time(12, 0), venue_id=None,
        status="diliburkan",
    )
    test_db.add(sess)
    await test_db.flush()
    test_db.add(SessionAttendance(id=uuid.uuid4(), session_id=sess.id, athlete_id=w["athlete"].id, status="hadir"))
    await test_db.commit()
    res = await async_client.get(f"{API}/athletes/{w['athlete'].id}/attendance", headers=w["parent_headers"])
    assert res.json()["data"]["total"] == 0
