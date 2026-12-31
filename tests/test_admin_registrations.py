"""Admin registration review — Tahap A (pendaftaran-a-api.md)."""
import uuid
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.registration import service
from app.api.v1.registration.service import CLUB_TZ
from app.core.security import hash_password
from app.core.seed import seed_permissions, seed_role_permissions, seed_roles
from app.models.audit import AuditLog
from app.models.coach import CoachProfile
from app.models.rbac import Role
from app.models.registration import Athlete, RegistrantProfile, TrialSession
from app.models.training import Program, ProgramSlot, Venue
from app.models.user import User
from app.schemas.registration import CapacityIn, ScheduleIn
from tests.test_training import actor  # noqa: F401  (fixture)

API = "/api/v1/admin/registrations"
ADMIN_MODULE = "app.api.v1.registration.admin_router.email_service"
#: One reused custom role (not a fresh one per test) — the role list elsewhere
#: paginates at 50 and is order-sensitive across the whole suite's shared DB.
_REVIEWER_SLUG = "test-admin-registration-reviewer"


@pytest.fixture
def reviewer(create_role, actor, test_db):  # noqa: F811
    async def _make():
        # create_role() does not dedupe RolePermission on a second call with the
        # same slug, so only grant the permission the first time this role is made.
        existing = (await test_db.execute(select(Role).where(Role.slug == _REVIEWER_SLUG))).scalar_one_or_none()
        role = await create_role(_REVIEWER_SLUG, permissions=[] if existing else ["registration.review"])
        return await actor(role=role)
    return _make


# ── Fixtures / helpers ───────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [
        u for u, in (await test_db.execute(
            select(User.id).where(User.email.like("rev-%@example.com") | User.email.like("coachrev-%@example.com"))
        ))
    ]
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("Rev prog %"))))]
    slots = [s for s, in (await test_db.execute(select(ProgramSlot.id).where(ProgramSlot.program_id.in_(progs))))]
    rev_venue_ids = [
        v for v, in (await test_db.execute(select(Venue.id).where(Venue.name.like("Rev venue %"))))
    ]
    await test_db.execute(delete(Athlete).where(Athlete.account_id.in_(users)))
    await test_db.execute(delete(TrialSession).where(TrialSession.program_slot_id.in_(slots)))
    # Slot khusus made in these tests: not tied to any program, so scoped by venue instead.
    await test_db.execute(
        delete(TrialSession).where(TrialSession.program_slot_id.is_(None), TrialSession.venue_id.in_(rev_venue_ids))
    )
    await test_db.execute(delete(CoachProfile).where(CoachProfile.user_id.in_(users)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(slots)))
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(Venue).where(Venue.name.like("Rev venue %")))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    await test_db.commit()


async def _program(test_db, weekday: int = 6, start=time(10), end=time(14)):
    venue = Venue(id=uuid.uuid4(), name=f"Rev venue {uuid.uuid4().hex[:6]}")
    prog = Program(id=uuid.uuid4(), name=f"Rev prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add_all([venue, prog])
    await test_db.flush()
    slot = ProgramSlot(
        id=uuid.uuid4(), program_id=prog.id, weekday=weekday, start_time=start, end_time=end, venue_id=venue.id
    )
    test_db.add(slot)
    await test_db.commit()
    await test_db.refresh(slot)
    return prog, slot, venue


def _submitted_days_ago(n: int) -> datetime:
    """A submitted_at that is exactly n WIB calendar days in the past, as naive UTC."""
    wib_date = service.club_today() - timedelta(days=n)
    wib_dt = datetime.combine(wib_date, time(8, 0), tzinfo=CLUB_TZ)
    return wib_dt.astimezone(UTC).replace(tzinfo=None)


async def _registrant(test_db, program_id, status="pending", days_ago=0, **kw) -> Athlete:
    user = User(
        id=uuid.uuid4(), name=kw.pop("parent_name", "Orang Tua Uji"),
        email=f"rev-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
    )
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name=kw.pop("name", f"Anak {uuid.uuid4().hex[:6]}"),
        birth_date=date(2016, 5, 2), sex="L", experience="none", gear="advice",
        program_id=program_id, status=status, reg_no=kw.pop("reg_no", f"REG-2612-{uuid.uuid4().hex[:4]}"),
        submitted_at=_submitted_days_ago(days_ago), media_consent=False,
        **kw,
    )
    test_db.add(athlete)
    await test_db.commit()
    await test_db.refresh(athlete)
    return user, athlete


async def _coach(test_db, status="active"):
    user = User(
        id=uuid.uuid4(), name="Coach Uji", email=f"coachrev-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
    )
    test_db.add(user)
    await test_db.flush()
    coach = CoachProfile(id=uuid.uuid4(), user_id=user.id, position="coach", status=status, specialization="Speed")
    test_db.add(coach)
    await test_db.commit()
    await test_db.refresh(coach)
    return coach


ALL_CHECKS = {"data": True, "setuju": True, "kontak": True, "sehat": True}


async def _complete_checks(async_client, headers, athlete_id):
    res = await async_client.put(f"{API}/{athlete_id}/checks", json=ALL_CHECKS, headers=headers)
    assert res.status_code == 200, res.text
    return res


async def _schedule(async_client, headers, athlete_id, slot, d: date, coach_id, contacted=False):
    return await async_client.post(
        f"{API}/{athlete_id}/schedule",
        json={"program_slot_id": str(slot.id), "date": d.isoformat(), "coach_id": str(coach_id), "contacted": contacted},
        headers=headers,
    )


def _first_matching_date(slot: ProgramSlot, today: date) -> date:
    window = service.trial_window(today)
    return next(d for d in window if d.weekday() == slot.weekday)


# ── Pure helpers (unit) ──────────────────────────────────────────────────────

def _ns(status, trial_attended, decision=None, assessment=None):
    return SimpleNamespace(status=status, trial_attended=trial_attended, decision=decision, assessment=assessment)


def test_stage_is_derived_never_stored():
    assert service.stage_of(_ns("pending", None)) == "baru"
    assert service.stage_of(_ns("trial", None)) == "jadwal"
    assert service.stage_of(_ns("trial", True)) == "asesmen"
    assert service.stage_of(_ns("declined", None)) == "selesai"
    # Tahap B: an assessment with no decision yet is "keputusan"; a decision
    # saved but not yet published keeps status "trial" and is also "selesai".
    assert service.stage_of(_ns("trial", True, assessment=object())) == "keputusan"
    assert service.stage_of(_ns("trial", True, decision="terima", assessment=object())) == "selesai"
    assert service.stage_of(_ns("active", True, decision="terima", assessment=object())) == "selesai"


def test_waiting_days_counts_wib_calendar_days_and_zero_once_selesai():
    today = service.club_today()
    submitted = _submitted_days_ago(3)
    assert service.waiting_days(submitted, "baru", today) == 3
    assert service.waiting_days(submitted, "selesai", today) == 0
    assert service.waiting_days(None, "baru", today) == 0


def test_trial_window_is_28_days_starting_tomorrow_wib():
    today = date(2026, 1, 1)
    window = service.trial_window(today)
    assert len(window) == 28
    assert window[0] == date(2026, 1, 2)
    assert window[-1] == date(2026, 1, 29)


# ── Permissions ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_without_registration_review_the_list_is_forbidden(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor(["dashboard.read"])
    assert (await async_client.get(f"{API}/", headers=headers)).status_code == 403


@pytest.mark.asyncio
async def test_an_ordinary_coach_is_forbidden(async_client, test_db, actor):  # noqa: F811
    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)
    coach_role = (await test_db.execute(select(Role).where(Role.slug == "coach"))).scalar_one()
    headers, _ = await actor(role=coach_role)
    assert (await async_client.get(f"{API}/", headers=headers)).status_code == 403


@pytest.mark.asyncio
async def test_head_coach_is_seeded_with_review_access(test_db):
    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)
    from app.models.rbac import Permission, RolePermission

    role = (await test_db.execute(select(Role).where(Role.slug == "head-coach"))).scalar_one()
    slugs = {
        p for p, in (await test_db.execute(
            select(Permission.slug)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .where(RolePermission.role_id == role.id)
        ))
    }
    assert "registration.review" in slugs


# ── List, counts, draft, Z-terminated timestamps ────────────────────────────

@pytest.mark.asyncio
async def test_draft_never_shows_and_list_orders_oldest_baru_first_with_counts(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    before = (await async_client.get(f"{API}/", headers=headers)).json()["data"]["counts"]

    _, draft = await _registrant(test_db, prog.id, status="draft")
    _, baru_old = await _registrant(test_db, prog.id, status="pending", days_ago=3)
    _, baru_new = await _registrant(test_db, prog.id, status="pending", days_ago=1)
    _, declined = await _registrant(
        test_db, prog.id, status="declined", decision_reason="Usia belum memenuhi", decided_at=datetime.now(UTC).replace(tzinfo=None)
    )

    res = await async_client.get(f"{API}/", headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    ids = [i["id"] for i in data["items"]]
    assert str(draft.id) not in ids
    assert ids.index(str(baru_old.id)) < ids.index(str(baru_new.id))
    assert data["items"][ids.index(str(baru_old.id))]["waiting_days"] == 3
    assert data["items"][ids.index(str(baru_new.id))]["waiting_days"] == 1
    assert data["items"][ids.index(str(baru_old.id))]["submitted_at"].endswith("Z")

    after = data["counts"]
    assert after["semua"] == before["semua"] + 3  # draft excluded
    assert after["baru"] == before["baru"] + 2
    assert after["selesai"] == before["selesai"] + 1
    assert after["baru_menunggu_2_hari"] == before["baru_menunggu_2_hari"] + 1  # only the 3-day one

    detail404 = await async_client.get(f"{API}/{draft.id}", headers=headers)
    assert detail404.status_code == 404


@pytest.mark.asyncio
async def test_q_filters_by_name_or_reg_no_case_insensitively(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    tag = uuid.uuid4().hex[:8]
    _, a = await _registrant(test_db, prog.id, name=f"Zahra Unik {tag}")
    res = await async_client.get(f"{API}/", params={"q": f"unik {tag}".upper()}, headers=headers)
    assert [i["id"] for i in res.json()["data"]["items"]] == [str(a.id)]
    res = await async_client.get(f"{API}/", params={"q": a.reg_no.lower()}, headers=headers)
    assert [i["id"] for i in res.json()["data"]["items"]] == [str(a.id)]


# ── Detail, checks ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_detail_shape_and_checks_only_editable_in_baru(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    parent, a = await _registrant(test_db, prog.id)

    res = await async_client.get(f"{API}/{a.id}", headers=headers)
    assert res.status_code == 200, res.text
    detail = res.json()["data"]
    assert detail["stage"] == "baru" and detail["trial"] is None and detail["decision"] is None
    assert detail["parent"]["email"] == parent.email
    assert detail["checks"] == {"data": False, "setuju": False, "kontak": False, "sehat": False}
    assert detail["submitted_at"].endswith("Z")

    res = await _complete_checks(async_client, headers, a.id)
    assert res.json()["data"]["checks"] == ALL_CHECKS

    log = (await test_db.execute(
        select(AuditLog).where(AuditLog.entity_id == str(a.id), AuditLog.action == "check")
    )).scalar_one()
    assert log.module == "registration" and log.new_value == ALL_CHECKS

    coach = await _coach(test_db)
    d = _first_matching_date(slot, service.club_today())
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        sched = await _schedule(async_client, headers, a.id, slot, d, coach.id)
    assert sched.status_code == 200, sched.text

    res = await async_client.put(f"{API}/{a.id}/checks", json=ALL_CHECKS, headers=headers)
    assert res.status_code == 409, res.text


# ── Scheduling: checks required, slot ownership, window, weekday, full ──────

@pytest.mark.asyncio
async def test_schedule_requires_complete_checks(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    coach = await _coach(test_db)
    d = _first_matching_date(slot, service.club_today())
    res = await _schedule(async_client, headers, a.id, slot, d, coach.id)
    assert res.status_code == 422 and res.json()["error"]["code"] == "REVIEW_CHECKS_INCOMPLETE"


@pytest.mark.asyncio
async def test_schedule_rejects_a_slot_from_another_program(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    other_prog, other_slot, _ = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    d = _first_matching_date(other_slot, service.club_today())
    res = await _schedule(async_client, headers, a.id, other_slot, d, coach.id)
    assert res.status_code == 422 and res.json()["error"]["code"] == "REGISTRATION_SLOT_INVALID"


@pytest.mark.asyncio
async def test_schedule_rejects_a_date_outside_the_28_day_window(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    too_far = service.club_today() + timedelta(days=40)
    too_far = next(d for d in (too_far + timedelta(days=i) for i in range(7)) if d.weekday() == slot.weekday)
    res = await _schedule(async_client, headers, a.id, slot, too_far, coach.id)
    assert res.status_code == 422 and res.json()["error"]["code"] == "REGISTRATION_TRIAL_DATE_INVALID"


@pytest.mark.asyncio
async def test_schedule_rejects_a_date_whose_weekday_does_not_match_the_slot(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    window = service.trial_window(service.club_today())
    wrong_day = next(d for d in window if d.weekday() != slot.weekday)
    res = await _schedule(async_client, headers, a.id, slot, wrong_day, coach.id)
    assert res.status_code == 422 and res.json()["error"]["code"] == "REGISTRATION_TRIAL_DATE_INVALID"


@pytest.mark.asyncio
async def test_schedule_rejects_an_inactive_coach(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db, status="inactive")
    d = _first_matching_date(slot, service.club_today())
    res = await _schedule(async_client, headers, a.id, slot, d, coach.id)
    assert res.status_code == 422 and res.json()["error"]["code"] == "REGISTRATION_COACH_INACTIVE"


@pytest.mark.asyncio
async def test_schedule_rejects_a_coach_that_does_not_exist(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    d = _first_matching_date(slot, service.club_today())
    res = await _schedule(async_client, headers, a.id, slot, d, uuid.uuid4())
    assert res.status_code == 422 and res.json()["error"]["code"] == "REGISTRATION_COACH_NOT_FOUND"


@pytest.mark.asyncio
async def test_schedule_and_capacity_refuse_a_slot_merged_away_by_a_class(async_client, test_db, actor, reviewer):  # noqa: F811
    """GET /trial-slots only offers the representative slot of a merged group
    (test_one_trial_choice_per_day_time_and_place); the non-representative
    sub-slot it hides must be refused by /schedule and /trial-slots/capacity
    the same way a slot from another program would be."""
    from tests.test_training import _seeded

    lv = (await _seeded(test_db))["level"]
    prog, swift, venue = await _program(test_db, weekday=5, start=time(10), end=time(12))
    swift.class_level_id = lv["Swift"].id
    sirius = ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=5, start_time=time(10),
                          end_time=time(14), venue_id=venue.id, class_level_id=lv["Sirius"].id)
    test_db.add(sirius)
    await test_db.commit()

    headers, _ = await reviewer()
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    d = _first_matching_date(swift, service.club_today())

    res = await _schedule(async_client, headers, a.id, sirius, d, coach.id)
    assert res.status_code == 422 and res.json()["error"]["code"] == "REGISTRATION_SLOT_INVALID"

    cap = await async_client.put(
        f"{API}/trial-slots/capacity",
        json={"program_slot_id": str(sirius.id), "date": d.isoformat(), "capacity": 3},
        headers=headers,
    )
    assert cap.status_code == 422 and cap.json()["error"]["code"] == "REGISTRATION_SLOT_INVALID"

    # The representative (swift) slot works, and the schedule response's trial
    # matches the capacity endpoint's shape for the same group: level_name
    # null and the representative's (not sirius's) end time, since a newcomer
    # is offered the merged choice, not any one class inside it.
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        ok = await _schedule(async_client, headers, a.id, swift, d, coach.id)
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["trial"]["end"] == "12:00:00"


@pytest.mark.asyncio
async def test_capacity_response_matches_the_trial_slots_item_for_the_same_group(
    async_client, test_db, actor, reviewer  # noqa: F811
):
    prog, slot, venue = await _program(test_db)
    headers, _ = await reviewer()
    _, a = await _registrant(test_db, prog.id)
    d = _first_matching_date(slot, service.club_today())

    cap = await async_client.put(
        f"{API}/trial-slots/capacity",
        json={"program_slot_id": str(slot.id), "date": d.isoformat(), "capacity": 4},
        headers=headers,
    )
    assert cap.status_code == 200, cap.text
    cap_item = cap.json()["data"]

    slots_res = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(a.id)}, headers=headers)
    list_item = next(i for i in slots_res.json()["data"] if i["date"] == d.isoformat())

    assert cap_item == list_item


@pytest.mark.asyncio
async def test_a_full_slot_is_refused_and_capacity_cannot_drop_below_booked(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    d = _first_matching_date(slot, service.club_today())

    cap = await async_client.put(
        f"{API}/trial-slots/capacity",
        json={"program_slot_id": str(slot.id), "date": d.isoformat(), "capacity": 1},
        headers=headers,
    )
    assert cap.status_code == 200, cap.text
    assert cap.json()["data"]["capacity"] == 1

    _, a1 = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a1.id)
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        assert (await _schedule(async_client, headers, a1.id, slot, d, coach.id)).status_code == 200

    _, a2 = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a2.id)
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        full = await _schedule(async_client, headers, a2.id, slot, d, coach.id)
    assert full.status_code == 409 and full.json()["error"]["code"] == "TRIAL_SLOT_FULL"

    # Raise capacity so a second child can book, then it may not drop below 2 booked.
    raise_cap = await async_client.put(
        f"{API}/trial-slots/capacity",
        json={"program_slot_id": str(slot.id), "date": d.isoformat(), "capacity": 2},
        headers=headers,
    )
    assert raise_cap.status_code == 200
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        assert (await _schedule(async_client, headers, a2.id, slot, d, coach.id)).status_code == 200

    below = await async_client.put(
        f"{API}/trial-slots/capacity",
        json={"program_slot_id": str(slot.id), "date": d.isoformat(), "capacity": 1},
        headers=headers,
    )
    assert below.status_code == 409 and below.json()["error"]["code"] == "TRIAL_CAPACITY_BELOW_BOOKED"

    slots_res = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(a1.id)}, headers=headers)
    assert slots_res.status_code == 200, slots_res.text
    item = next(i for i in slots_res.json()["data"] if i["date"] == d.isoformat())
    assert item["booked"] == 2 and item["capacity"] == 2 and item["full"] is True


@pytest.mark.asyncio
async def test_schedule_sends_email_and_a_mail_failure_does_not_fail_the_request(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    d = _first_matching_date(slot, service.club_today())

    sent = AsyncMock()
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=sent):
        res = await _schedule(async_client, headers, a.id, slot, d, coach.id, contacted=True)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["stage"] == "jadwal" and data["trial"]["scheduled_at"].endswith("Z")
    sent.assert_awaited_once()

    log = (await test_db.execute(
        select(AuditLog).where(AuditLog.entity_id == str(a.id), AuditLog.action == "schedule")
    )).scalar_one()
    assert log.module == "registration"

    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock(side_effect=OSError("no smtp"))):
        again = await _schedule(async_client, headers, a.id, slot, d, coach.id)
    assert again.status_code == 200, again.text


# ── Attendance ───────────────────────────────────────────────────────────────

async def _schedule_and_bring_to_today(async_client, test_db, headers, a, slot, coach):
    """Schedule inside the real window, then move the session's date to today
    (as if time had passed) so attendance can be recorded."""
    d = _first_matching_date(slot, service.club_today())
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        res = await _schedule(async_client, headers, a.id, slot, d, coach.id)
    assert res.status_code == 200, res.text
    sess_id = uuid.UUID(res.json()["data"]["trial"]["session_id"])
    sess = await test_db.get(TrialSession, sess_id)
    sess.date = service.club_today()
    await test_db.commit()
    return sess


@pytest.mark.asyncio
async def test_attendance_before_the_session_date_is_refused(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    d = _first_matching_date(slot, service.club_today())
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        await _schedule(async_client, headers, a.id, slot, d, coach.id)
    res = await async_client.post(f"{API}/{a.id}/attendance", json={"attended": True}, headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "TRIAL_NOT_YET"


@pytest.mark.asyncio
async def test_attended_moves_to_asesmen(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    await _schedule_and_bring_to_today(async_client, test_db, headers, a, slot, coach)

    res = await async_client.post(f"{API}/{a.id}/attendance", json={"attended": True}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["stage"] == "asesmen"
    log = (await test_db.execute(
        select(AuditLog).where(AuditLog.entity_id == str(a.id), AuditLog.action == "attendance")
    )).scalar_one()
    assert log.new_value == {"attended": True}


@pytest.mark.asyncio
async def test_not_attended_goes_back_to_baru_and_counts_an_absence(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    await _schedule_and_bring_to_today(async_client, test_db, headers, a, slot, coach)

    res = await async_client.post(f"{API}/{a.id}/attendance", json={"attended": False}, headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["stage"] == "baru" and data["trial"] is None
    # checks tetap (not wiped by the attendance change).
    assert data["checks"] == ALL_CHECKS

    # Rescheduling from baru proves the absence was kept and the slot is free again.
    d = _first_matching_date(slot, service.club_today())
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        again = await _schedule(async_client, headers, a.id, slot, d, coach.id)
    assert again.status_code == 200, again.text
    again_data = again.json()["data"]
    assert again_data["stage"] == "jadwal" and again_data["trial"]["absences"] == 1


@pytest.mark.asyncio
async def test_attendance_only_applies_in_jadwal_not_after(async_client, test_db, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    await _schedule_and_bring_to_today(async_client, test_db, headers, a, slot, coach)

    first = await async_client.post(f"{API}/{a.id}/attendance", json={"attended": True}, headers=headers)
    assert first.status_code == 200 and first.json()["data"]["stage"] == "asesmen"

    again = await async_client.post(f"{API}/{a.id}/attendance", json={"attended": True}, headers=headers)
    assert again.status_code == 409 and again.json()["error"]["code"] == "REGISTRATION_REVIEW_WRONG_STAGE"


# ── Reject ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_reject_requires_a_note_when_the_reason_is_lainnya(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    res = await async_client.post(f"{API}/{a.id}/reject", json={"reason": "Lainnya"}, headers=headers)
    assert res.status_code == 422

    res = await async_client.post(
        f"{API}/{a.id}/reject", json={"reason": "Lainnya", "note": "Catatan wajib"}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["decision"]["reason"] == "Lainnya"


@pytest.mark.asyncio
async def test_reject_needs_an_admitted_reason_and_is_audited_and_mail_failure_is_tolerated(
    async_client, test_db, actor, reviewer  # noqa: F811
):
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)

    bad = await async_client.post(f"{API}/{a.id}/reject", json={"reason": "Alasan buatan"}, headers=headers)
    assert bad.status_code == 422

    with patch(f"{ADMIN_MODULE}.send_registration_declined_email", new=AsyncMock(side_effect=OSError("no smtp"))):
        res = await async_client.post(
            f"{API}/{a.id}/reject", json={"reason": "Usia belum memenuhi"}, headers=headers
        )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["stage"] == "selesai" and data["decision"]["reason"] == "Usia belum memenuhi"
    assert data["decision"]["decided_at"].endswith("Z")

    log = (await test_db.execute(
        select(AuditLog).where(AuditLog.entity_id == str(a.id), AuditLog.action == "reject")
    )).scalar_one()
    assert log.new_value == {"reason": "Usia belum memenuhi", "note": None}


# ── Coaches dropdown ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_coaches_endpoint_lists_only_active(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    active = await _coach(test_db, status="active")
    inactive = await _coach(test_db, status="inactive")
    res = await async_client.get(f"{API}/coaches", headers=headers)
    assert res.status_code == 200, res.text
    ids = {c["id"] for c in res.json()["data"]}
    assert str(active.id) in ids and str(inactive.id) not in ids


# ── Parent-facing /registration/me ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_registration_me_shows_trial_while_scheduled_and_decision_once_declined(
    async_client, test_db, actor, auth_headers, reviewer  # noqa: F811
):
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    parent, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    d = _first_matching_date(slot, service.club_today())
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        await _schedule(async_client, headers, a.id, slot, d, coach.id)

    parent_headers = auth_headers(parent)
    res = await async_client.get("/api/v1/registration/me", headers=parent_headers)
    assert res.status_code == 200, res.text
    athlete_out = next(x for x in res.json()["data"]["athletes"] if x["id"] == str(a.id))
    assert athlete_out["status"] == "trial" and athlete_out["trial"]["venue"] == venue.name
    assert athlete_out["trial"]["coach_name"] == coach.user.name
    assert athlete_out["decision"] is None

    with patch(f"{ADMIN_MODULE}.send_registration_declined_email", new=AsyncMock()):
        await async_client.post(
            f"{API}/{a.id}/reject", json={"reason": "Perlu surat izin dokter dulu"}, headers=headers
        )
    res = await async_client.get("/api/v1/registration/me", headers=parent_headers)
    athlete_out = next(x for x in res.json()["data"]["athletes"] if x["id"] == str(a.id))
    assert athlete_out["decision"] == {"reason": "Perlu surat izin dokter dulu", "note": None}
    assert athlete_out["trial"] is None
    # Tahap B: unchanged behaviour — a Tahap-A reject never touches report_*,
    # so /registration/me keeps showing the old `decision` field and `report`
    # (the Tahap B field) stays null; the admin list instead treats this as
    # already "published" (contract §Stage: Tahap-A reject counts as
    # published) by falling back to decided_at.
    assert athlete_out["report"] is None

    list_res = await async_client.get(f"{API}/", headers=headers)
    item = next(i for i in list_res.json()["data"]["items"] if i["id"] == str(a.id))
    assert item["stage"] == "selesai"
    assert item["report_published_at"] is not None


@pytest.mark.asyncio
async def test_one_trial_choice_per_day_time_and_place(async_client, test_db, actor, reviewer):  # noqa: F811
    """Reguler Weekend meets as one slot per class; a newcomer has no class yet,
    so the classes that start together collapse into one choice with the
    lowest class's hours (Swift 10–12), and a different start stays separate."""
    from tests.test_training import _seeded

    lv = (await _seeded(test_db))["level"]
    prog, swift, venue = await _program(test_db, weekday=5, start=time(10), end=time(12))
    swift.class_level_id = lv["Swift"].id
    for name in ("Sirius", "Canopus 1"):
        test_db.add(ProgramSlot(
            id=uuid.uuid4(), program_id=prog.id, weekday=5, start_time=time(10),
            end_time=time(14), venue_id=venue.id, class_level_id=lv[name].id,
            # Sirius's early slot would collapse into Swift's merged choice
            # anyway (never shown on its own — see the "ten" assertion
            # below); modelled as inactive, same as a real club would: at
            # most one ACTIVE slot per (program, weekday, class level)
            # (kelola-pelatihan-v7.md §B1). Trial-slot choices, first-session
            # dates and schedule text now all read ACTIVE slots only
            # (independent review follow-up, 24 Des 2026), so this is no
            # longer "doesn't matter which one" — it genuinely must be the
            # inactive one, or the grouping below would see two live slots
            # for Sirius on the same day.
            is_active=(name != "Sirius"),
        ))
    late = ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=5, start_time=time(15),
                       end_time=time(17), venue_id=venue.id, class_level_id=lv["Sirius"].id)
    test_db.add(late)
    await test_db.commit()
    _, a = await _registrant(test_db, prog.id)
    headers, _ = await reviewer()

    res = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(a.id)}, headers=headers)
    assert res.status_code == 200, res.text
    items = res.json()["data"]
    saturdays = {i["date"] for i in items}
    assert len(items) == 2 * len(saturdays), items
    ten = [i for i in items if i["start"] == "10:00:00"]
    assert {i["program_slot_id"] for i in ten} == {str(swift.id)}
    assert {(i["end"], i["level_name"]) for i in ten} == {("12:00:00", None)}
    three = [i for i in items if i["start"] == "15:00:00"]
    assert {(i["program_slot_id"], i["level_name"]) for i in three} == {(str(late.id), "Sirius")}


@pytest.mark.asyncio
async def test_a_deactivated_slot_is_never_offered_anywhere(async_client, test_db, reviewer):  # noqa: F811
    """Independent review follow-up (24 Des 2026): a slot kept only for its
    session history (kontrak kelola-pelatihan-v7.md §0 — `is_active=False`)
    must never again look like a live choice: not a trial slot, not a first-
    session date, not a schedule text, not a Pelatihan studio plan session.
    """
    from app.api.v1.training import plans as plans_service
    from tests.test_training import _seeded

    lv = (await _seeded(test_db))["level"]
    prog, slot, venue = await _program(test_db, weekday=3, start=time(16), end=time(18))
    slot.class_level_id = lv["Swift"].id
    await test_db.commit()

    _, a = await _registrant(test_db, prog.id)
    headers, _ = await reviewer()

    # Still active: a real choice, a real first session, a real schedule.
    res = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(a.id)}, headers=headers)
    assert any(i["program_slot_id"] == str(slot.id) for i in res.json()["data"])
    venues = {venue.id: venue.name}
    program = await test_db.get(Program, prog.id, populate_existing=True)
    assert service.schedule_text(program, venues) != "Jadwal diumumkan"
    assert service.class_schedule_text(program, lv["Swift"].id, venues) != "Jadwal diumumkan"
    rep_slot, first_date = await service._first_session(test_db, prog.id, lv["Swift"].id)
    assert rep_slot is not None and first_date is not None
    month = first_date.replace(day=1)
    preview = await plans_service.preview(test_db, lv["Swift"].id, prog.id, month)
    assert any(s["date"] == first_date for s in preview)

    # Deactivated: none of the above offers it any more.
    slot.is_active = False
    await test_db.commit()
    program = await test_db.get(Program, prog.id, populate_existing=True)

    res = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(a.id)}, headers=headers)
    assert res.json()["data"] == []

    assert service.schedule_text(program, venues) == "Jadwal diumumkan"
    assert service.class_schedule_text(program, lv["Swift"].id, venues) == "Jadwal diumumkan"

    rep_slot, first_date = await service._first_session(test_db, prog.id, lv["Swift"].id)
    assert rep_slot is None and first_date is None

    preview = await plans_service.preview(test_db, lv["Swift"].id, prog.id, month)
    assert preview == []


# ── Slot khusus ('+ Tambah slot') — pendaftaran-slot-khusus.md ──────────────

async def _venue(test_db) -> Venue:
    venue = Venue(id=uuid.uuid4(), name=f"Rev venue custom {uuid.uuid4().hex[:6]}")
    test_db.add(venue)
    await test_db.commit()
    await test_db.refresh(venue)
    return venue


async def _create_custom(async_client, headers, d: date, start: str, end: str, venue_id, capacity=6):
    return await async_client.post(
        f"{API}/trial-sessions",
        json={"date": d.isoformat(), "start": start, "end": end, "venue_id": str(venue_id), "capacity": capacity},
        headers=headers,
    )


@pytest.mark.asyncio
async def test_create_custom_slot_validates_date_time_and_venue(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    today = service.club_today()
    tomorrow = today + timedelta(days=1)

    too_far = await _create_custom(async_client, headers, today + timedelta(days=91), "10:00:00", "12:00:00", venue.id)
    assert too_far.status_code == 422 and too_far.json()["error"]["code"] == "TRIAL_DATE_OUT_OF_RANGE"

    yesterday = await _create_custom(async_client, headers, today - timedelta(days=1), "10:00:00", "12:00:00", venue.id)
    assert yesterday.status_code == 422 and yesterday.json()["error"]["code"] == "TRIAL_DATE_OUT_OF_RANGE"

    bad_time = await _create_custom(async_client, headers, tomorrow, "12:00:00", "10:00:00", venue.id)
    assert bad_time.status_code == 422 and bad_time.json()["error"]["code"] == "TRIAL_TIME_INVALID"

    # Fix the clock at 12:00 WIB: "an hour ago" and "an hour from now" must not
    # wrap past midnight when the suite runs late at night (CI ran at 23:28 WIB).
    noon = datetime.combine(today, time(12, 0), tzinfo=CLUB_TZ)
    with patch.object(service, "club_now", return_value=noon):
        # Walk-in: started 5 minutes ago but still running → allowed.
        today_running = await _create_custom(async_client, headers, today, "11:55:00", "13:00:00", venue.id)
        today_over = await _create_custom(async_client, headers, today, "10:00:00", "11:30:00", venue.id)
        today_later = await _create_custom(async_client, headers, today, "12:30:00", "13:30:00", venue.id)
    assert today_running.status_code == 201, today_running.text
    assert today_over.status_code == 422 and today_over.json()["error"]["code"] == "TRIAL_TIME_PASSED"
    assert today_later.status_code == 201, today_later.text

    bad_venue = await _create_custom(async_client, headers, tomorrow, "10:00:00", "12:00:00", uuid.uuid4())
    assert bad_venue.status_code == 422 and bad_venue.json()["error"]["code"] == "REGISTRATION_VENUE_INVALID"

    ok = await _create_custom(async_client, headers, tomorrow, "10:00:00", "12:00:00", venue.id, capacity=4)
    assert ok.status_code == 201, ok.text
    item = ok.json()["data"]
    assert item["custom"] is True and item["program_slot_id"] is None
    assert item["key"] == f"custom:{item['trial_session_id']}"
    assert item["capacity"] == 4 and item["booked"] == 0 and item["full"] is False
    assert item["venue"] == venue.name

    dup = await _create_custom(async_client, headers, tomorrow, "10:00:00", "12:00:00", venue.id, capacity=4)
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "TRIAL_SESSION_EXISTS"

    log = (await test_db.execute(
        select(AuditLog).where(
            AuditLog.entity_id == item["trial_session_id"], AuditLog.action == "create_trial_session"
        )
    )).scalar_one()
    assert log.module == "registration"


@pytest.mark.asyncio
async def test_custom_slot_appears_for_any_program_and_is_scheduled_and_full(
    async_client, test_db, actor, reviewer  # noqa: F811
):
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    prog_a, _slot_a, _ = await _program(test_db)
    prog_b, _slot_b, _ = await _program(test_db, weekday=5)
    _, a1 = await _registrant(test_db, prog_a.id)
    _, a2 = await _registrant(test_db, prog_b.id)  # a different program entirely
    await _complete_checks(async_client, headers, a1.id)
    await _complete_checks(async_client, headers, a2.id)
    coach = await _coach(test_db)
    tomorrow = service.club_today() + timedelta(days=1)

    created = await _create_custom(async_client, headers, tomorrow, "09:00:00", "10:00:00", venue.id, capacity=1)
    assert created.status_code == 201, created.text
    sess_id = created.json()["data"]["trial_session_id"]

    slots_for_a1 = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(a1.id)}, headers=headers)
    slots_for_a2 = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(a2.id)}, headers=headers)
    for res in (slots_for_a1, slots_for_a2):
        item = next(i for i in res.json()["data"] if i["trial_session_id"] == sess_id)
        assert item["custom"] is True and item["venue"] == venue.name

    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()) as sent:
        sched = await async_client.post(
            f"{API}/{a1.id}/schedule",
            json={"trial_session_id": sess_id, "coach_id": str(coach.id), "contacted": False},
            headers=headers,
        )
    assert sched.status_code == 200, sched.text
    trial = sched.json()["data"]["trial"]
    assert trial["venue"] == venue.name and trial["start"] == "09:00:00" and trial["end"] == "10:00:00"
    assert trial["scheduled_at"].endswith("Z")
    sent.assert_awaited_once()

    full = await async_client.post(
        f"{API}/{a2.id}/schedule",
        json={"trial_session_id": sess_id, "coach_id": str(coach.id), "contacted": False},
        headers=headers,
    )
    assert full.status_code == 409 and full.json()["error"]["code"] == "TRIAL_SLOT_FULL"


@pytest.mark.asyncio
async def test_custom_slot_shows_its_own_time_and_venue_on_registration_me(
    async_client, test_db, actor, auth_headers, reviewer  # noqa: F811
):
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    prog, _slot, _ = await _program(test_db)
    parent, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    tomorrow = service.club_today() + timedelta(days=1)

    created = await _create_custom(async_client, headers, tomorrow, "08:00:00", "09:00:00", venue.id)
    sess_id = created.json()["data"]["trial_session_id"]
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        sched = await async_client.post(
            f"{API}/{a.id}/schedule",
            json={"trial_session_id": sess_id, "coach_id": str(coach.id), "contacted": False},
            headers=headers,
        )
    assert sched.status_code == 200, sched.text

    me = await async_client.get("/api/v1/registration/me", headers=auth_headers(parent))
    assert me.status_code == 200, me.text
    athlete_out = next(x for x in me.json()["data"]["athletes"] if x["id"] == str(a.id))
    assert athlete_out["trial"]["venue"] == venue.name
    assert athlete_out["trial"]["start"] == "08:00:00" and athlete_out["trial"]["end"] == "09:00:00"


@pytest.mark.asyncio
async def test_custom_slot_capacity_via_trial_session_id(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    tomorrow = service.club_today() + timedelta(days=1)
    created = await _create_custom(async_client, headers, tomorrow, "11:00:00", "12:00:00", venue.id, capacity=2)
    sess_id = created.json()["data"]["trial_session_id"]

    cap = await async_client.put(
        f"{API}/trial-slots/capacity", json={"trial_session_id": sess_id, "capacity": 5}, headers=headers
    )
    assert cap.status_code == 200, cap.text
    assert cap.json()["data"]["capacity"] == 5 and cap.json()["data"]["custom"] is True

    both = await async_client.put(
        f"{API}/trial-slots/capacity",
        json={"trial_session_id": sess_id, "program_slot_id": str(uuid.uuid4()), "date": tomorrow.isoformat(),
              "capacity": 5},
        headers=headers,
    )
    assert both.status_code == 422

    neither = await async_client.put(f"{API}/trial-slots/capacity", json={"capacity": 5}, headers=headers)
    assert neither.status_code == 422


@pytest.mark.asyncio
async def test_delete_custom_slot_empty_ok_in_use_409_program_slot_422(
    async_client, test_db, actor, reviewer  # noqa: F811
):
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    prog, slot, _ = await _program(test_db)
    tomorrow = service.club_today() + timedelta(days=1)

    created = await _create_custom(async_client, headers, tomorrow, "13:00:00", "14:00:00", venue.id)
    sess_id = created.json()["data"]["trial_session_id"]

    # A program slot session is not deletable here.
    cap = await async_client.put(
        f"{API}/trial-slots/capacity",
        json={"program_slot_id": str(slot.id), "date": _first_matching_date(slot, service.club_today()).isoformat(),
              "capacity": 6},
        headers=headers,
    )
    program_sess_id = cap.json()["data"]["trial_session_id"]
    not_custom = await async_client.delete(f"{API}/trial-sessions/{program_sess_id}", headers=headers)
    assert not_custom.status_code == 422 and not_custom.json()["error"]["code"] == "TRIAL_SESSION_NOT_CUSTOM"

    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
        booked = await async_client.post(
            f"{API}/{a.id}/schedule",
            json={"trial_session_id": sess_id, "coach_id": str(coach.id), "contacted": False},
            headers=headers,
        )
    assert booked.status_code == 200, booked.text

    in_use = await async_client.delete(f"{API}/trial-sessions/{sess_id}", headers=headers)
    assert in_use.status_code == 409 and in_use.json()["error"]["code"] == "TRIAL_SESSION_IN_USE"

    with patch(f"{ADMIN_MODULE}.send_registration_declined_email", new=AsyncMock()):
        await async_client.post(f"{API}/{a.id}/reject", json={"reason": "Usia belum memenuhi"}, headers=headers)

    emptied = await async_client.delete(f"{API}/trial-sessions/{sess_id}", headers=headers)
    assert emptied.status_code == 200, emptied.text

    log = (await test_db.execute(
        select(AuditLog).where(AuditLog.entity_id == sess_id, AuditLog.action == "delete_trial_session")
    )).scalar_one()
    assert log.module == "registration"


@pytest.mark.asyncio
async def test_schedule_refuses_a_custom_slot_whose_date_or_time_already_passed(
    async_client, test_db, actor, reviewer  # noqa: F811
):
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    prog, _slot, _ = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)

    # Make the custom slot for tomorrow (passes creation's own future-date rule),
    # then move it into the past directly so schedule's own window check is exercised.
    tomorrow = service.club_today() + timedelta(days=1)
    created = await _create_custom(async_client, headers, tomorrow, "10:00:00", "11:00:00", venue.id)
    sess_id = uuid.UUID(created.json()["data"]["trial_session_id"])
    sess = await test_db.get(TrialSession, sess_id)
    sess.date = service.club_today() - timedelta(days=1)
    await test_db.commit()

    res = await async_client.post(
        f"{API}/{a.id}/schedule",
        json={"trial_session_id": str(sess_id), "coach_id": str(coach.id), "contacted": False},
        headers=headers,
    )
    assert res.status_code == 422 and res.json()["error"]["code"] == "REGISTRATION_TRIAL_DATE_INVALID"


@pytest.mark.asyncio
async def test_venues_endpoint_lists_only_active(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    active = Venue(id=uuid.uuid4(), name=f"Rev venue active {uuid.uuid4().hex[:6]}", is_active=True)
    inactive = Venue(id=uuid.uuid4(), name=f"Rev venue inactive {uuid.uuid4().hex[:6]}", is_active=False)
    test_db.add_all([active, inactive])
    await test_db.commit()
    res = await async_client.get(f"{API}/venues", headers=headers)
    assert res.status_code == 200, res.text
    names = {v["name"] for v in res.json()["data"]}
    assert active.name in names and inactive.name not in names


@pytest.mark.asyncio
async def test_schedule_refuses_a_custom_slot_deleted_just_before_the_lock(
    async_client, test_db, actor, reviewer  # noqa: F811
):
    """A locked select, not an unlocked check then a separate locked fetch:
    if the (still-empty) slot khusus is gone by the time we look, that must be
    a clean 422, never an unhandled NoResultFound (500)."""
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    prog, _slot, _ = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    tomorrow = service.club_today() + timedelta(days=1)

    created = await _create_custom(async_client, headers, tomorrow, "10:00:00", "11:00:00", venue.id)
    sess_id = created.json()["data"]["trial_session_id"]
    deleted = await async_client.delete(f"{API}/trial-sessions/{sess_id}", headers=headers)
    assert deleted.status_code == 200, deleted.text

    res = await async_client.post(
        f"{API}/{a.id}/schedule",
        json={"trial_session_id": sess_id, "coach_id": str(coach.id), "contacted": False},
        headers=headers,
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "REGISTRATION_SLOT_INVALID"


@pytest.mark.asyncio
async def test_schedule_refuses_a_custom_slot_deleted_between_check_and_lock(
    async_client, test_db, actor, reviewer  # noqa: F811
):
    """Same bug as the test above, but the delete lands squarely inside the
    window a correct implementation must close: after schedule_trial's first
    look at the slot khusus, before it (re-)locks the row. A single locked
    select has no such window; two separate reads (one unlocked) do."""
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    prog, _slot, _ = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    tomorrow = service.club_today() + timedelta(days=1)

    created = await _create_custom(async_client, headers, tomorrow, "10:00:00", "11:00:00", venue.id)
    sess_id = uuid.UUID(created.json()["data"]["trial_session_id"])

    orig_execute = AsyncSession.execute

    async def _racey_execute(self, statement, *args, **kwargs):
        # The exact moment schedule_trial is about to lock the slot khusus
        # row: have "another admin" delete it right then, same as a genuine
        # race would. A correct single locked select just finds nothing; the
        # old two-step version's separate scalar_one() crashed here instead.
        is_the_lock_select = (
            isinstance(statement, Select)
            and statement._for_update_arg is not None
            and any(getattr(t, "name", None) == "trial_sessions" for t in statement.get_final_froms())
        )
        if is_the_lock_select and not getattr(self, "_raced_once", False):
            self._raced_once = True
            await orig_execute(self, delete(TrialSession).where(TrialSession.id == sess_id))
            await self.commit()
        return await orig_execute(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", new=_racey_execute):
        res = await async_client.post(
            f"{API}/{a.id}/schedule",
            json={"trial_session_id": str(sess_id), "coach_id": str(coach.id), "contacted": False},
            headers=headers,
        )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "REGISTRATION_SLOT_INVALID"


def test_schedule_in_needs_exactly_one_target():
    """ScheduleIn's own validator, isolated from any downstream check that
    might coincidentally also reject a bad combination for other reasons."""
    coach_id = uuid.uuid4()
    with pytest.raises(ValueError, match="salah satu saja"):
        ScheduleIn(coach_id=coach_id)  # neither
    with pytest.raises(ValueError, match="salah satu saja"):
        ScheduleIn(
            coach_id=coach_id, trial_session_id=uuid.uuid4(),
            program_slot_id=uuid.uuid4(), date=date(2026, 1, 1),
        )  # both
    # Exactly one of each shape is fine.
    ScheduleIn(coach_id=coach_id, trial_session_id=uuid.uuid4())
    ScheduleIn(coach_id=coach_id, program_slot_id=uuid.uuid4(), date=date(2026, 1, 1))


def test_capacity_in_needs_exactly_one_target():
    with pytest.raises(ValueError, match="salah satu saja"):
        CapacityIn(capacity=6)  # neither
    with pytest.raises(ValueError, match="salah satu saja"):
        CapacityIn(
            capacity=6, trial_session_id=uuid.uuid4(), program_slot_id=uuid.uuid4(), date=date(2026, 1, 1)
        )  # both
    CapacityIn(capacity=6, trial_session_id=uuid.uuid4())
    CapacityIn(capacity=6, program_slot_id=uuid.uuid4(), date=date(2026, 1, 1))


@pytest.mark.asyncio
async def test_schedule_body_needs_exactly_one_target(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, _ = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    coach = await _coach(test_db)
    d = _first_matching_date(slot, service.club_today())

    neither = await async_client.post(
        f"{API}/{a.id}/schedule", json={"coach_id": str(coach.id), "contacted": False}, headers=headers,
    )
    assert neither.status_code == 422, neither.text

    both = await async_client.post(
        f"{API}/{a.id}/schedule",
        json={"trial_session_id": str(uuid.uuid4()), "program_slot_id": str(slot.id), "date": d.isoformat(),
              "coach_id": str(coach.id), "contacted": False},
        headers=headers,
    )
    assert both.status_code == 422, both.text


@pytest.mark.asyncio
async def test_capacity_body_needs_exactly_one_target(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    _prog, slot, _ = await _program(test_db)
    d = _first_matching_date(slot, service.club_today())

    neither = await async_client.put(f"{API}/trial-slots/capacity", json={"capacity": 6}, headers=headers)
    assert neither.status_code == 422, neither.text

    both = await async_client.put(
        f"{API}/trial-slots/capacity",
        json={"trial_session_id": str(uuid.uuid4()), "program_slot_id": str(slot.id), "date": d.isoformat(),
              "capacity": 6},
        headers=headers,
    )
    assert both.status_code == 422, both.text


@pytest.mark.asyncio
async def test_walk_in_slot_khusus_now_can_be_listed_booked_and_attended(
    async_client, test_db, actor, reviewer  # noqa: F811
):
    """Walk-in trial: a slot khusus that started minutes ago (still running) is
    listed, bookable and its attendance can be recorded the same day; once it
    has ended it is neither listed nor bookable."""
    headers, _ = await reviewer()
    venue = await _venue(test_db)
    prog, _slot, _ = await _program(test_db)
    _, a = await _registrant(test_db, prog.id)
    _, late = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, a.id)
    await _complete_checks(async_client, headers, late.id)
    coach = await _coach(test_db)
    today = service.club_today()
    noon = datetime.combine(today, time(12, 0), tzinfo=CLUB_TZ)
    after = datetime.combine(today, time(13, 30), tzinfo=CLUB_TZ)

    with patch.object(service, "club_now", return_value=noon):
        created = await _create_custom(async_client, headers, today, "11:55:00", "13:00:00", venue.id)
        assert created.status_code == 201, created.text
        sess_id = created.json()["data"]["trial_session_id"]
        listed = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(a.id)}, headers=headers)
        assert sess_id in {i["trial_session_id"] for i in listed.json()["data"]}
        with patch(f"{ADMIN_MODULE}.send_trial_scheduled_email", new=AsyncMock()):
            sched = await async_client.post(
                f"{API}/{a.id}/schedule",
                json={"trial_session_id": sess_id, "coach_id": str(coach.id), "contacted": True},
                headers=headers,
            )
        assert sched.status_code == 200, sched.text
    att = await async_client.post(f"{API}/{a.id}/attendance", json={"attended": True}, headers=headers)
    assert att.status_code == 200, att.text

    with patch.object(service, "club_now", return_value=after):
        listed = await async_client.get(f"{API}/trial-slots", params={"athlete_id": str(late.id)}, headers=headers)
        assert sess_id not in {i["trial_session_id"] for i in listed.json()["data"]}
        too_late = await async_client.post(
            f"{API}/{late.id}/schedule",
            json={"trial_session_id": sess_id, "coach_id": str(coach.id), "contacted": True},
            headers=headers,
        )
    assert too_late.status_code == 422 and too_late.json()["error"]["code"] == "REGISTRATION_TRIAL_DATE_INVALID"
