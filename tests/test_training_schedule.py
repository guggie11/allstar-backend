"""Kelola pelatihan v7 Tahap 1 — program schedule (kontrak
kelola-pelatihan-v7.md §0-1): safe upsert-in-place of a program's slots, and
the design-form schedule shape (days/start/end/venue + per-level overrides +
"Satu sesi bersama semua level").
"""
import uuid
from datetime import date, time, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.api.v1.sessions import service as sessions_service
from app.api.v1.training import service as training_service
from app.api.v1.training.service import _format_days, _schedule_text, _slots_from_schedule
from app.core.training_seed import seed_training
from app.models.coach import CoachProfile
from app.models.registration import Athlete
from app.models.session import SessionAttendance, TrainingSession, TrainingSessionCoach
from app.models.training import (
    ClassLevel,
    ClassLevelCoach,
    Program,
    ProgramSlot,
    TrainingTier,
    Venue,
)
from app.models.user import User

API = "/api/v1/training"
PASSWORD = "Str0ng@Pass1"
ALL = ["training.read", "training.create", "training.update", "training.delete"]


# ── Cleanup: this file creates its own levels/programs/venues ──────────────


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    progs = [p.id for p in (await test_db.execute(select(Program).where(Program.name.like("KPV7 %")))).scalars()]
    levels = [lv.id for lv in (await test_db.execute(select(ClassLevel).where(ClassLevel.name.like("KPV7 %")))).scalars()]
    tiers = [t.id for t in (await test_db.execute(select(TrainingTier).where(TrainingTier.name.like("KPV7 %")))).scalars()]
    venues = [v.id for v in (await test_db.execute(select(Venue).where(Venue.name.like("KPV7 %")))).scalars()]
    athletes = [a.id for a in (await test_db.execute(select(Athlete).where(Athlete.name.like("KPV7 %")))).scalars()]
    users = [u.id for u in (await test_db.execute(select(User).where(User.name.like("KPV7 %")))).scalars()]
    slots = [s.id for s in (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id.in_(progs)))).scalars()]
    sessions = [
        s.id for s in (await test_db.execute(select(TrainingSession).where(TrainingSession.program_slot_id.in_(slots)))).scalars()
    ]
    await test_db.execute(delete(SessionAttendance).where(SessionAttendance.session_id.in_(sessions)))
    await test_db.execute(delete(TrainingSessionCoach).where(TrainingSessionCoach.session_id.in_(sessions)))
    await test_db.execute(delete(TrainingSession).where(TrainingSession.id.in_(sessions)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(ClassLevelCoach).where(ClassLevelCoach.class_level_id.in_(levels)))
    coach_ids = [c.id for c in (await test_db.execute(select(CoachProfile).where(CoachProfile.user_id.in_(users)))).scalars()]
    await test_db.execute(delete(CoachProfile).where(CoachProfile.id.in_(coach_ids)))
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(slots)))
    for prog in (await test_db.execute(select(Program).where(Program.id.in_(progs)))).scalars():
        prog.levels = []
        await test_db.delete(prog)
    await test_db.flush()
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id.in_(levels)))
    await test_db.execute(delete(TrainingTier).where(TrainingTier.id.in_(tiers)))
    await test_db.execute(delete(Venue).where(Venue.id.in_(venues)))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    await test_db.commit()


def _name(prefix="X"):
    return f"KPV7 {prefix} {uuid.uuid4().hex[:6]}"


async def _tier(db):
    t = TrainingTier(id=uuid.uuid4(), name=_name("tier"), order_index=0)
    db.add(t)
    await db.flush()
    return t


async def _level(db, tier, name=None):
    lv = ClassLevel(id=uuid.uuid4(), name=name or _name("level"), tier_id=tier.id, order_index=0)
    db.add(lv)
    await db.flush()
    return lv


async def _venue(db, name=None):
    v = Venue(id=uuid.uuid4(), name=name or _name("venue"), order_index=0)
    db.add(v)
    await db.flush()
    return v


async def _program(db, name=None, levels=None, kind="regular"):
    p = Program(id=uuid.uuid4(), name=name or _name("program"), kind=kind, levels=levels or [], order_index=0)
    db.add(p)
    await db.flush()
    return p


# ── Pure mapping (kontrak §1) ────────────────────────────────────────────


def test_no_days_or_by_appointment_means_no_slots():
    assert _slots_from_schedule([], time(10), time(12), None, False, False, [], [uuid.uuid4()]) == []
    assert _slots_from_schedule([5, 6], time(10), time(12), None, False, True, [], [uuid.uuid4()]) == []
    assert _slots_from_schedule([5, 6], None, None, None, False, False, [], [uuid.uuid4()]) == []


def test_together_makes_one_null_level_slot_per_day():
    venue = uuid.uuid4()
    lvl = uuid.uuid4()
    out = _slots_from_schedule([2], time(18, 30), time(20, 30), venue, True, False, [], [lvl])
    assert out == [{"weekday": 2, "class_level_id": None, "start_time": time(18, 30), "end_time": time(20, 30), "venue_id": venue}]


def test_per_level_override_wins_over_program_time():
    venue = uuid.uuid4()
    swift, other = uuid.uuid4(), uuid.uuid4()
    out = _slots_from_schedule(
        [5, 6], time(10), time(14), venue, False, False,
        [{"class_level_id": swift, "start_time": time(10), "end_time": time(12)}],
        [swift, other],
    )
    by_level = {(s["weekday"], s["class_level_id"]): (s["start_time"], s["end_time"]) for s in out}
    assert by_level[(5, swift)] == (time(10), time(12))
    assert by_level[(6, swift)] == (time(10), time(12))
    assert by_level[(5, other)] == (time(10), time(14))
    assert len(out) == 4


def test_format_days_matches_the_design_join_rule():
    # design schedText: two days joined with " & ", three+ with ", ".
    assert _format_days([5, 6]) == "Sab & Min"
    assert _format_days([0, 3]) == "Sen & Kam"
    assert _format_days([0, 1, 2]) == "Sen, Sel, Rab"


def test_schedule_text_format():
    assert _schedule_text([5, 6], time(10), time(14), "Lucky Square Lt. 5") == "Sab & Min \u00b7 10:00\u201314:00 \u00b7 Lucky Square Lt. 5"
    assert _schedule_text([], None, None, None) == "Tanpa jadwal tetap"
    assert _schedule_text([], None, None, None, by_appointment=True) == "Sesuai janji"


# ── Dev-like data round-trips exactly (kontrak §1) ──────────────────────────


@pytest.mark.asyncio
async def test_dev_seed_schedule_round_trips(test_db):
    await seed_training(test_db)
    programs = {p.name: p for p in (await test_db.execute(select(Program))).scalars()}
    levels = {lv.name: lv for lv in (await test_db.execute(select(ClassLevel))).scalars()}

    weekday = programs["Reguler Weekday"]
    view = training_service._program_schedule_view(weekday)
    assert view["text"] == "Sen & Kam \u00b7 16:00\u201318:00 \u00b7 Lucky Square Lt. 5"
    # The seed stores Reguler Weekday as one combined (NULL-level) slot per
    # day — every level happens to share the time, which round-trips to
    # together=True; this is distinct from an *intentional* "Satu sesi
    # bersama semua level" toggle, but the two are indistinguishable from
    # the slots alone, which is exactly what §1's "read back from the
    # slots themselves" rule implies.
    assert view["together"] is True
    assert view["overrides"] == []

    weekend = programs["Reguler Weekend"]
    view = training_service._program_schedule_view(weekend)
    assert view["text"] == "Sab & Min \u00b7 10:00\u201314:00 \u00b7 Lucky Square Lt. 5"
    assert view["overrides"] == [
        {"class_level_id": levels["Swift"].id, "start_time": time(10), "end_time": time(12)}
    ]
    swift_text = training_service._level_schedule_text(weekend, levels["Swift"].id)
    assert swift_text == "Sab & Min \u00b7 10:00\u201312:00 \u00b7 Lucky Square Lt. 5"
    canopus_text = training_service._level_schedule_text(weekend, levels["Canopus 1"].id)
    assert canopus_text == "Sab & Min \u00b7 10:00\u201314:00 \u00b7 Lucky Square Lt. 5"

    bersama = programs["Latihan bersama semua level"]
    view = training_service._program_schedule_view(bersama)
    assert view["together"] is True
    assert view["text"] == "Rab \u00b7 18:30\u201320:30 \u00b7 Parkir P2 Trans Studio Mall"

    privat = programs["Privat"]
    assert training_service._program_schedule_view(privat)["text"] == "Sesuai janji"
    fun = programs["Fun Holiday"]
    assert training_service._program_schedule_view(fun)["text"] == "Tanpa jadwal tetap"


# ── Write path: schedule -> slots (kontrak §1) ──────────────────────────────


@pytest.mark.asyncio
async def test_create_program_with_schedule_reproduces_the_design_mapping(test_db):
    tier = await _tier(test_db)
    swift = await _level(test_db, tier, _name("Swift"))
    other1 = await _level(test_db, tier, _name("Other1"))
    other2 = await _level(test_db, tier, _name("Other2"))
    venue = await _venue(test_db, _name("Lucky"))
    await test_db.commit()

    from app.schemas.training import ProgramCreate, ScheduleIn, ScheduleOverrideIn

    create = ProgramCreate(
        name=_name("Weekend"), kind="regular",
        level_ids=[swift.id, other1.id, other2.id],
        schedule=ScheduleIn(
            days=[5, 6], start_time=time(10), end_time=time(14), venue_id=venue.id, together=False,
            overrides=[ScheduleOverrideIn(class_level_id=swift.id, start_time=time(10), end_time=time(12))],
        ),
    )
    row = await training_service.create_program(test_db, create)
    out = training_service.program_out(row)
    assert out["schedule_text"] == f"Sab & Min \u00b7 10:00\u201314:00 \u00b7 {venue.name}"
    assert out["schedule"]["overrides"] == [
        {"class_level_id": swift.id, "start_time": time(10), "end_time": time(12)}
    ]
    slots = (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == row.id))).scalars().all()
    assert len(slots) == 6  # 2 days * 3 levels
    assert all(s.is_active for s in slots)
    assert {s.class_level_id for s in slots} == {swift.id, other1.id, other2.id}


@pytest.mark.asyncio
async def test_together_toggle_creates_a_combined_null_level_slot(test_db):
    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    from app.schemas.training import ProgramCreate, ScheduleIn

    create = ProgramCreate(
        name=_name("Bersama"), level_ids=[lv.id],
        schedule=ScheduleIn(days=[2], start_time=time(18, 30), end_time=time(20, 30), venue_id=venue.id, together=True),
    )
    row = await training_service.create_program(test_db, create)
    slots = (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == row.id))).scalars().all()
    assert len(slots) == 1
    assert slots[0].class_level_id is None
    out = training_service.program_out(row)
    assert out["schedule"]["together"] is True


@pytest.mark.asyncio
async def test_by_appointment_program_has_no_slots_and_sesuai_janji_text(test_db):
    from app.schemas.training import ProgramCreate, ScheduleIn

    create = ProgramCreate(name=_name("Privat"), kind="private", schedule=ScheduleIn(by_appointment=True))
    row = await training_service.create_program(test_db, create)
    assert row.slots == []
    out = training_service.program_out(row)
    assert out["schedule_text"] == "Sesuai janji"


# ── Section 0: safe upsert-in-place ─────────────────────────────────────────


def _next_weekday(wd: int) -> date:
    base = date.today() + timedelta(days=21)
    return base + timedelta(days=(wd - base.weekday()) % 7)


async def _program_with_generated_sessions(test_db, weekday=5):
    """A schedule-managed program with one level, one slot, and a real
    generated session for the coming `weekday` (so updating/removing the
    slot must go through the safety rail, not a blind replace)."""
    from app.schemas.training import ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()

    create = ProgramCreate(
        name=_name("Safety"), level_ids=[lv.id],
        schedule=ScheduleIn(days=[weekday], start_time=time(10), end_time=time(12), venue_id=venue.id),
    )
    row = await training_service.create_program(test_db, create)
    await test_db.commit()

    monday = _next_weekday(weekday) - timedelta(days=weekday)
    await sessions_service.ensure_week(test_db, monday)
    await test_db.commit()
    return row.id, lv.id, venue.id


@pytest.mark.asyncio
async def test_removing_a_day_deactivates_its_slot_instead_of_deleting(test_db):
    """kontrak kelola-pelatihan-v7.md §0: a slot that already generated
    sessions must survive a schedule update as an inactive row, not be
    deleted (would hit training_sessions.program_slot_id ondelete=RESTRICT)."""
    program_id, _lv, _venue = await _program_with_generated_sessions(test_db)
    program = await test_db.get(Program, program_id, populate_existing=True)
    old_slot_id = program.slots[0].id
    assert len(program.slots) == 1

    from app.schemas.training import ProgramUpdate, ScheduleIn

    update = ProgramUpdate(schedule=ScheduleIn(days=[], start_time=None, end_time=None))
    await training_service.update_program(test_db, program_id, update)
    await test_db.commit()

    program = await test_db.get(Program, program_id, populate_existing=True)
    assert len(program.all_slots) == 1
    assert program.all_slots[0].id == old_slot_id
    assert program.all_slots[0].is_active is False
    assert program.slots == []  # not a live choice for anything else anymore
    # ensure_week must not resurrect a session for the now-inactive slot.
    before = (await test_db.execute(select(TrainingSession).where(TrainingSession.program_slot_id == old_slot_id))).scalars().all()
    await sessions_service.ensure_week(test_db, date.today())
    after = (await test_db.execute(select(TrainingSession).where(TrainingSession.program_slot_id == old_slot_id))).scalars().all()
    assert len(before) == len(after)


@pytest.mark.asyncio
async def test_removing_a_day_cancels_future_unopened_sessions_but_keeps_opened_ones(test_db):
    program_id, lv_id, venue_id = await _program_with_generated_sessions(test_db, weekday=5)
    program = await test_db.get(Program, program_id, populate_existing=True)
    slot_id = program.slots[0].id
    sessions = (
        await test_db.execute(select(TrainingSession).where(TrainingSession.program_slot_id == slot_id))
    ).scalars().all()
    assert len(sessions) == 1
    future_unopened = sessions[0]
    assert future_unopened.status == "terjadwal" and future_unopened.roster_opened_at is None

    # A second, already-opened (hence immovable) session, dated in the past
    # relative to "today" so the safety rail's date filter cannot just
    # happen to skip it by accident.
    opened = TrainingSession(
        id=uuid.uuid4(), program_slot_id=slot_id, date=date.today() - timedelta(days=7),
        class_level_id=lv_id, program_id=program_id, start_time=time(10), end_time=time(12),
        venue_id=venue_id, status="berlangsung", roster_opened_at=date.today(),
    )
    test_db.add(opened)
    await test_db.commit()

    from app.schemas.training import ProgramUpdate, ScheduleIn

    update = ProgramUpdate(schedule=ScheduleIn(days=[], start_time=None, end_time=None))
    await training_service.update_program(test_db, program_id, update)
    await test_db.commit()

    remaining_ids = {
        s.id for s in (await test_db.execute(select(TrainingSession).where(TrainingSession.program_slot_id == slot_id))).scalars()
    }
    assert future_unopened.id not in remaining_ids  # cancelled: terjadwal + unopened
    assert opened.id in remaining_ids  # untouched: already opened


@pytest.mark.asyncio
async def test_time_change_updates_future_unopened_sessions_only(test_db):
    program_id, lv_id, venue_id = await _program_with_generated_sessions(test_db, weekday=5)
    program = await test_db.get(Program, program_id, populate_existing=True)
    slot_id = program.slots[0].id
    venue2 = await _venue(test_db)
    await test_db.commit()

    opened = TrainingSession(
        id=uuid.uuid4(), program_slot_id=slot_id, date=date.today() - timedelta(days=7),
        class_level_id=lv_id, program_id=program_id, start_time=time(10), end_time=time(12),
        venue_id=venue_id, status="terkirim", roster_opened_at=date.today(),
    )
    test_db.add(opened)
    await test_db.commit()

    from app.schemas.training import ProgramUpdate, ScheduleIn

    update = ProgramUpdate(
        schedule=ScheduleIn(days=[5], start_time=time(11), end_time=time(13), venue_id=venue2.id)
    )
    await training_service.update_program(test_db, program_id, update)
    await test_db.commit()

    rows = {
        s.id: s for s in (await test_db.execute(select(TrainingSession).where(TrainingSession.program_slot_id == slot_id))).scalars()
    }
    future = next(s for s in rows.values() if s.id != opened.id)
    assert future.start_time == time(11) and future.end_time == time(13) and future.venue_id == venue2.id
    sent = rows[opened.id]
    assert sent.start_time == time(10) and sent.end_time == time(12) and sent.venue_id == venue_id


@pytest.mark.asyncio
async def test_slot_without_sessions_is_hard_deleted_not_deactivated(test_db):
    """A slot nobody ever generated a session from is just removed: there
    is no history to protect."""
    from app.schemas.training import ProgramCreate, ProgramUpdate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    create = ProgramCreate(
        name=_name("NoSessions"), level_ids=[lv.id],
        schedule=ScheduleIn(days=[0, 3], start_time=time(16), end_time=time(18), venue_id=venue.id),
    )
    row = await training_service.create_program(test_db, create)
    await test_db.commit()

    await training_service.update_program(
        test_db, row.id, ProgramUpdate(schedule=ScheduleIn(days=[0], start_time=time(16), end_time=time(18), venue_id=venue.id))
    )
    await test_db.commit()
    slots = (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == row.id))).scalars().all()
    assert len(slots) == 1
    assert slots[0].weekday == 0
    assert slots[0].is_active is True


# ── Level add/remove follows the schedule (kontrak §1) ──────────────────────


@pytest.mark.asyncio
async def test_level_added_to_schedule_program_gets_a_slot_automatically(test_db):
    from app.schemas.training import ProgramCreate, ProgramUpdate, ScheduleIn

    tier = await _tier(test_db)
    lv1 = await _level(test_db, tier)
    lv2 = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    create = ProgramCreate(
        name=_name("Grow"), level_ids=[lv1.id],
        schedule=ScheduleIn(days=[0], start_time=time(16), end_time=time(18), venue_id=venue.id),
    )
    row = await training_service.create_program(test_db, create)
    await test_db.commit()

    row = await training_service.update_program(
        test_db, row.id,
        ProgramUpdate(level_ids=[lv1.id, lv2.id], schedule=ScheduleIn(days=[0], start_time=time(16), end_time=time(18), venue_id=venue.id)),
    )
    await test_db.commit()
    slots = (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == row.id, ProgramSlot.is_active.is_(True)))).scalars().all()
    assert {s.class_level_id for s in slots} == {lv1.id, lv2.id}
    # The new level gets the program's default time, no override.
    new_slot = next(s for s in slots if s.class_level_id == lv2.id)
    assert (new_slot.start_time, new_slot.end_time) == (time(16), time(18))


@pytest.mark.asyncio
async def test_level_removed_from_schedule_program_deactivates_its_slot(test_db):
    program_id, lv_id, venue_id = await _program_with_generated_sessions(test_db, weekday=1)
    from app.schemas.training import ProgramUpdate, ScheduleIn

    await training_service.update_program(
        test_db, program_id,
        ProgramUpdate(level_ids=[], schedule=ScheduleIn(days=[1], start_time=time(10), end_time=time(12), venue_id=venue_id)),
    )
    await test_db.commit()
    slots = (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == program_id))).scalars().all()
    assert len(slots) == 1
    assert slots[0].is_active is False  # kept: it already has a session


# ── Sabotage: a blind "row.slots = slots" replace must fail these ──────────


@pytest.mark.asyncio
async def test_sabotage_blind_slot_replace_would_violate_the_sessions_fk(test_db):
    """If `_apply_slots_safely` regressed to the old `row.slots = slots`
    blind replace, deleting a slot with a generated session would hit
    training_sessions.program_slot_id ondelete=RESTRICT. This test commits
    (not just flushes) after the schedule update specifically so a
    regression surfaces as a real IntegrityError, not a lazily-deferred one.
    """
    program_id, _lv, _venue = await _program_with_generated_sessions(test_db)
    from app.schemas.training import ProgramUpdate, ScheduleIn

    # Drop the only day: under the safe path the slot is deactivated; a
    # blind replace would try to delete it and raise IntegrityError here.
    await training_service.update_program(
        test_db, program_id, ProgramUpdate(schedule=ScheduleIn(days=[], start_time=None, end_time=None))
    )
    await test_db.commit()  # would raise under a blind replace


@pytest.mark.asyncio
async def test_sabotage_everyone_sharing_the_majority_time_shows_no_fake_overrides(test_db):
    """If the majority-time tie-break or the override diff were wrong,
    every level sharing the same time would spuriously show up as an
    "override" (kontrak §1: overrides = levels that DIFFER)."""
    from app.schemas.training import ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    a = await _level(test_db, tier)
    b = await _level(test_db, tier)
    c = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    create = ProgramCreate(
        name=_name("Uniform"), level_ids=[a.id, b.id, c.id],
        schedule=ScheduleIn(days=[0, 3], start_time=time(16), end_time=time(18), venue_id=venue.id),
    )
    row = await training_service.create_program(test_db, create)
    out = training_service.program_out(row)
    assert out["schedule"]["overrides"] == []


# ── Level "Program" toggles (owner decision 24 Des 2026) ────────────────────
# A level joining/leaving a program from the LEVEL side (ClassLevelCreate/
# Update.program_ids) must follow the same §0/§1 rules as the program side.


async def _athlete(db, program, level, status="active"):
    user = User(
        id=uuid.uuid4(), name=_name("user"), email=f"{uuid.uuid4().hex[:10]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    db.add(user)
    await db.flush()
    a = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=True, name=_name("athlete"),
        birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
        program_id=program.id, status=status, level_id=level.id,
    )
    db.add(a)
    await db.flush()
    return a


@pytest.mark.asyncio
async def test_level_joining_a_program_from_the_level_side_gets_a_slot(test_db):
    from app.schemas.training import ClassLevelCreate, ClassLevelUpdate, ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    existing_level = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("Join"), level_ids=[existing_level.id],
            schedule=ScheduleIn(days=[0], start_time=time(16), end_time=time(18), venue_id=venue.id),
        ),
    )
    await test_db.commit()

    new_level = await training_service.create_level(
        test_db, ClassLevelCreate(name=_name("NewJoiner"), tier_id=tier.id, program_ids=[program.id]),
    )
    await test_db.commit()
    slots = (
        await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == program.id, ProgramSlot.is_active.is_(True)))
    ).scalars().all()
    assert {s.class_level_id for s in slots} == {existing_level.id, new_level.id}
    new_slot = next(s for s in slots if s.class_level_id == new_level.id)
    assert (new_slot.start_time, new_slot.end_time) == (time(16), time(18))  # program time, no override

    # Leaving again (update path), no active members: just deactivated/removed.
    await training_service.update_level(test_db, new_level.id, ClassLevelUpdate(program_ids=[]))
    await test_db.commit()
    slots = (
        await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == program.id, ProgramSlot.class_level_id == new_level.id))
    ).scalars().all()
    assert slots == []  # no sessions ever generated for it: hard deleted


@pytest.mark.asyncio
async def test_leaving_a_program_deactivates_slot_with_sessions_under_the_safety_rail(test_db):
    from app.schemas.training import ClassLevelUpdate, ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("Leave"), level_ids=[lv.id],
            schedule=ScheduleIn(days=[1], start_time=time(10), end_time=time(12), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    monday = _next_weekday(1) - timedelta(days=1)
    await sessions_service.ensure_week(test_db, monday)
    await test_db.commit()

    await training_service.update_level(test_db, lv.id, ClassLevelUpdate(program_ids=[]))
    await test_db.commit()

    slots = (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == program.id))).scalars().all()
    assert len(slots) == 1
    assert slots[0].is_active is False  # kept: it already has a session
    program_row = await test_db.get(Program, program.id, populate_existing=True)
    assert lv.id not in {level.id for level in program_row.levels}


@pytest.mark.asyncio
async def test_leaving_a_program_with_active_members_is_refused(test_db):
    from app.schemas.training import ClassLevelUpdate, ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("Members"), level_ids=[lv.id],
            schedule=ScheduleIn(days=[1], start_time=time(10), end_time=time(12), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    await _athlete(test_db, program, lv, status="active")
    await test_db.commit()

    from app.core.exceptions import AppException

    with pytest.raises(AppException) as exc_info:
        await training_service.update_level(test_db, lv.id, ClassLevelUpdate(program_ids=[]))
    assert exc_info.value.status_code == 409
    assert "atlet aktif" in exc_info.value.message
    assert "Pindahkan atlet" in exc_info.value.message

    # Nothing changed: the level is still in the program, with its slot intact.
    program_row = await test_db.get(Program, program.id, populate_existing=True)
    assert lv.id in {level.id for level in program_row.levels}
    slots = (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == program.id, ProgramSlot.is_active.is_(True)))).scalars().all()
    assert len(slots) == 1


@pytest.mark.asyncio
async def test_leaving_is_allowed_once_members_are_inactive_or_moved(test_db):
    """A cuti/nonaktif athlete does not block (member_counts/the join-guard
    both only count status=='active')."""
    from app.schemas.training import ClassLevelUpdate, ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("Cuti"), level_ids=[lv.id],
            schedule=ScheduleIn(days=[1], start_time=time(10), end_time=time(12), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    await _athlete(test_db, program, lv, status="cuti")
    await test_db.commit()

    await training_service.update_level(test_db, lv.id, ClassLevelUpdate(program_ids=[]))
    await test_db.commit()
    program_row = await test_db.get(Program, program.id, populate_existing=True)
    assert lv.id not in {level.id for level in program_row.levels}


@pytest.mark.asyncio
async def test_level_response_exposes_program_ids(test_db):
    from app.schemas.training import ClassLevelCreate, ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(name=_name("Expose"), schedule=ScheduleIn(by_appointment=True)),
    )
    await test_db.commit()
    lv = await training_service.create_level(
        test_db, ClassLevelCreate(name=_name("Exposed"), tier_id=tier.id, program_ids=[program.id]),
    )
    await test_db.commit()
    ids = await training_service.level_program_ids(test_db, [lv.id])
    assert ids[lv.id] == [program.id]


@pytest.mark.asyncio
async def test_sabotage_a_naive_program_delete_guard_would_miss_inactive_members(test_db):
    """If the active-member guard were replaced with a bare `used` check (as
    used elsewhere for hard-delete guards) instead of filtering
    status=='active', an inactive/cuti member would wrongly block — or,
    the reverse regression, an active member would wrongly NOT block. This
    pins the exact status this guard must key off."""
    from app.schemas.training import ClassLevelUpdate, ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("Sabotage"), level_ids=[lv.id],
            schedule=ScheduleIn(days=[1], start_time=time(10), end_time=time(12), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    await _athlete(test_db, program, lv, status="nonaktif")
    await test_db.commit()

    # An inactive member must NOT block leaving.
    await training_service.update_level(test_db, lv.id, ClassLevelUpdate(program_ids=[]))
    await test_db.commit()
    program_row = await test_db.get(Program, program.id, populate_existing=True)
    assert lv.id not in {level.id for level in program_row.levels}


# ── Review REQUEST_CHANGES fixes ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_b1_duplicate_slot_key_in_raw_payload_is_rejected(test_db):
    """review B1: two raw slots for the same (weekday, class_level_id) would
    both stay active forever — `_apply_slots_safely` keys its upsert on
    exactly that pair and only ever sees the last one in the dict."""
    from app.schemas.training import ProgramCreate, SlotIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    dup = [
        SlotIn(weekday=1, start_time=time(16), end_time=time(18), venue_id=venue.id, class_level_id=lv.id),
        SlotIn(weekday=1, start_time=time(19), end_time=time(21), venue_id=venue.id, class_level_id=lv.id),
    ]
    with pytest.raises(ValidationError) as exc_info:  # -> 422 at the API layer
        ProgramCreate(name=_name("Dup"), level_ids=[lv.id], slots=dup)
    assert "slot" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_b1_duplicate_combined_slot_same_day_is_rejected(test_db):
    """Two NULL-level (combined) slots on the same day are the same bug in
    disguise — the partial unique index covers this key separately."""
    from app.schemas.training import ProgramCreate, SlotIn

    dup = [
        SlotIn(weekday=2, start_time=time(18), end_time=time(19)),
        SlotIn(weekday=2, start_time=time(20), end_time=time(21)),
    ]
    with pytest.raises(ValidationError):
        ProgramCreate(name=_name("DupCombined"), slots=dup)


@pytest.mark.asyncio
async def test_sabotage_b1_db_index_refuses_a_duplicate_bypassing_the_app_check(test_db):
    """If the schema-level dedupe check were ever bypassed (bug, or a
    caller writing ORM rows directly like a migration backfill would), the
    partial unique index must still refuse it at the database level."""
    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    program = await _program(test_db, levels=[lv])
    await test_db.commit()
    test_db.add(ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=1, start_time=time(16), end_time=time(18),
        venue_id=venue.id, class_level_id=lv.id, is_active=True,
    ))
    await test_db.commit()
    test_db.add(ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=1, start_time=time(19), end_time=time(21),
        venue_id=venue.id, class_level_id=lv.id, is_active=True,
    ))
    with pytest.raises(IntegrityError):
        await test_db.commit()
    await test_db.rollback()


@pytest.mark.asyncio
async def test_l6_duplicate_override_for_same_level_is_rejected(test_db):
    """review L6: two overrides for the same level in one schedule payload
    — the second would silently win with no signal to the caller."""
    from app.schemas.training import ScheduleIn, ScheduleOverrideIn

    lv = uuid.uuid4()
    with pytest.raises(ValidationError) as exc_info:
        ScheduleIn(
            days=[5, 6], start_time=time(10), end_time=time(14),
            overrides=[
                ScheduleOverrideIn(class_level_id=lv, start_time=time(10), end_time=time(12)),
                ScheduleOverrideIn(class_level_id=lv, start_time=time(11), end_time=time(13)),
            ],
        )
    assert "level" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_m3_deleting_a_program_with_members_and_history_has_a_specific_message(test_db):
    from app.schemas.training import ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("InUse"), level_ids=[lv.id],
            schedule=ScheduleIn(days=[1], start_time=time(10), end_time=time(12), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    await _athlete(test_db, program, lv, status="active")
    monday = _next_weekday(1) - timedelta(days=1)
    await sessions_service.ensure_week(test_db, monday)
    await test_db.commit()

    from app.core.exceptions import AppException

    with pytest.raises(AppException) as exc_info:
        await training_service.delete_program(test_db, program.id)
    assert exc_info.value.status_code == 409
    assert "atlet" in exc_info.value.message and "riwayat sesi" in exc_info.value.message
    assert program.name in exc_info.value.message

    # Still there: the precheck must not have deleted anything.
    assert await test_db.get(Program, program.id) is not None


@pytest.mark.asyncio
async def test_m3_usage_reflects_program_members_and_sessions(test_db):
    from app.schemas.training import ProgramCreate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("Usage"), level_ids=[lv.id],
            schedule=ScheduleIn(days=[1], start_time=time(10), end_time=time(12), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    await _athlete(test_db, program, lv, status="active")
    await test_db.commit()

    usage = await training_service._usage(test_db, Program)
    assert usage.get(program.id, 0) >= 1


@pytest.mark.asyncio
async def test_m4_switching_kind_to_private_without_a_schedule_clears_it(test_db):
    from app.schemas.training import ProgramCreate, ProgramUpdate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("WasRegular"), kind="regular", level_ids=[lv.id],
            schedule=ScheduleIn(days=[1, 3], start_time=time(16), end_time=time(18), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    assert len(program.slots) > 0

    row = await training_service.update_program(test_db, program.id, ProgramUpdate(kind="private"))
    await test_db.commit()
    assert row.kind == "private"
    slots = (await test_db.execute(select(ProgramSlot).where(ProgramSlot.program_id == row.id, ProgramSlot.is_active.is_(True)))).scalars().all()
    assert slots == []
    out = training_service.program_out(row)
    assert out["schedule_text"] == "Sesuai janji"


@pytest.mark.asyncio
async def test_m4_already_private_kind_unchanged_does_not_clobber_schedule(test_db):
    """Only a kind CHANGE to private auto-clears; patching something else
    on an already-private program must leave its (explicitly set) schedule
    alone."""
    from app.schemas.training import ProgramCreate, ProgramUpdate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("Privat"), kind="private", level_ids=[lv.id],
            schedule=ScheduleIn(days=[1], start_time=time(9), end_time=time(10), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    assert len(program.slots) == 1

    row = await training_service.update_program(test_db, program.id, ProgramUpdate(description="catatan baru"))
    await test_db.commit()
    assert len(row.slots) == 1  # untouched


@pytest.mark.asyncio
async def test_l5_venue_usage_counts_only_active_slots(test_db):
    from app.schemas.training import ProgramCreate, ProgramUpdate, ScheduleIn

    tier = await _tier(test_db)
    lv = await _level(test_db, tier)
    venue = await _venue(test_db)
    await test_db.commit()
    program = await training_service.create_program(
        test_db, ProgramCreate(
            name=_name("VenueUse"), level_ids=[lv.id],
            schedule=ScheduleIn(days=[1], start_time=time(10), end_time=time(12), venue_id=venue.id),
        ),
    )
    await test_db.commit()
    monday = _next_weekday(1) - timedelta(days=1)
    await sessions_service.ensure_week(test_db, monday)
    await test_db.commit()
    usage_before = await training_service._usage(test_db, Venue)
    assert usage_before.get(venue.id, 0) == 1

    # Deactivate the slot (schedule cleared) — the venue is free again even
    # though the slot (with its session history) still references it.
    await training_service.update_program(
        test_db, program.id, ProgramUpdate(schedule=ScheduleIn(days=[], start_time=None, end_time=None))
    )
    await test_db.commit()
    usage_after = await training_service._usage(test_db, Venue)
    assert usage_after.get(venue.id, 0) == 0


@pytest.mark.asyncio
async def test_sabotage_program_dot_slots_must_never_show_inactive_ones(test_db):
    """Independent review follow-up (24 Des 2026): schedule text, trial
    choices, first-session dates and Pelatihan studio plan sessions all
    read the `Program.slots` ORM relationship directly — if it ever went
    back to returning every slot regardless of `is_active` (the relationship
    used to be a plain back_populates, no filter), a deactivated slot would
    look live again everywhere at once, silently."""
    program_id, _lv, _venue = await _program_with_generated_sessions(test_db, weekday=3)
    program = await test_db.get(Program, program_id, populate_existing=True)
    assert len(program.slots) == 1  # still active at this point

    from app.schemas.training import ProgramUpdate, ScheduleIn

    await training_service.update_program(
        test_db, program_id, ProgramUpdate(schedule=ScheduleIn(days=[], start_time=None, end_time=None))
    )
    await test_db.commit()

    program = await test_db.get(Program, program_id, populate_existing=True)
    assert program.slots == [], (
        "Program.slots returned an inactive slot — it must be filtered to is_active only "
        "(every other feature reading program.slots relies on this)"
    )
    assert len(program.all_slots) == 1  # history is still there, just not under `.slots`
