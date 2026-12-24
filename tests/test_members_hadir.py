"""Kolom Hadir di Anggota (kontrak anggota-hadir.md)."""
import uuid
from datetime import date, time, timedelta

import pytest
from sqlalchemy import delete, select

from app.api.v1.members import service as members_service
from app.api.v1.registration.service import club_today
from app.models.registration import Athlete
from app.models.session import SessionAttendance, SessionEvent, TrainingSession
from app.models.training import ClassLevel, Program, ProgramSlot
from tests.test_members import API, _level, _member, _program, actor  # noqa: F401


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    """Own prefix (MH program/level) so this file's sessions never leak
    into other suites' absolute row-count assertions on the shared test_db."""
    yield
    await test_db.rollback()
    progs = [
        p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("MH prog %"))))
    ]
    levels = [
        lv for lv, in (await test_db.execute(select(ClassLevel.id).where(ClassLevel.name.like("MH lvl %"))))
    ]
    athletes = [
        a for a, in (
            await test_db.execute(
                select(Athlete.id).where(Athlete.level_id.in_(levels) | Athlete.program_id.in_(progs))
            )
        )
    ]
    slots = [s for s, in (await test_db.execute(select(ProgramSlot.id).where(ProgramSlot.program_id.in_(progs))))]
    sessions = [
        s for s, in (
            await test_db.execute(select(TrainingSession.id).where(TrainingSession.program_slot_id.in_(slots)))
        )
    ]
    await test_db.execute(delete(SessionEvent).where(SessionEvent.session_id.in_(sessions)))
    await test_db.execute(delete(SessionAttendance).where(SessionAttendance.session_id.in_(sessions)))
    await test_db.execute(delete(TrainingSession).where(TrainingSession.id.in_(sessions)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(slots)))
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id.in_(levels)))
    await test_db.commit()


async def _mh_program(test_db) -> Program:
    return await _program(test_db, name=f"MH prog {uuid.uuid4().hex[:8]}")


async def _mh_level(test_db) -> ClassLevel:
    return await _level(test_db, name=f"MH lvl {uuid.uuid4().hex[:8]}")


async def _slot(test_db, program: Program, level: ClassLevel) -> ProgramSlot:
    slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=0, start_time=time(8, 0), end_time=time(9, 0),
        class_level_id=level.id,
    )
    test_db.add(slot)
    await test_db.commit()
    await test_db.refresh(slot)
    return slot


async def _session(
    test_db, slot: ProgramSlot, *, on: date, status: str = "terkirim",
) -> TrainingSession:
    s = TrainingSession(
        id=uuid.uuid4(), program_slot_id=slot.id, date=on, class_level_id=slot.class_level_id,
        program_id=slot.program_id, start_time=slot.start_time, end_time=slot.end_time,
        venue_id=None, plan_session_id=None, status=status,
        sent_at=None if status != "terkirim" else date.today(),
    )
    test_db.add(s)
    await test_db.commit()
    await test_db.refresh(s)
    return s


async def _attend(test_db, session: TrainingSession, athlete: Athlete, status: str) -> SessionAttendance:
    row = SessionAttendance(id=uuid.uuid4(), session_id=session.id, athlete_id=athlete.id, status=status)
    test_db.add(row)
    await test_db.commit()
    return row


# ── Rule: rounding, izin excluded, alpa counted ──────────────────────────────


@pytest.mark.asyncio
async def test_rounding_and_izin_excluded(test_db):
    """2 hadir + 1 telat + 1 izin + 1 alpa -> izin excluded entirely, so
    (2+1)/(2+1+1) = 75% exactly (chosen to make a rounding mistake show)."""
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)

    statuses = ["hadir", "hadir", "telat", "izin", "alpa"]
    for i, st in enumerate(statuses):
        sess = await _session(test_db, slot, on=today - timedelta(days=i))
        await _attend(test_db, sess, m, st)

    pct = await members_service.attendance_pct_map(test_db, [m.id], today)
    assert pct[m.id] == 75


@pytest.mark.asyncio
async def test_rounds_to_nearest_integer(test_db):
    """2 hadir out of 3 countable = 66.67% -> rounds to 67, not truncates to 66."""
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)

    for i, st in enumerate(["hadir", "hadir", "alpa"]):
        sess = await _session(test_db, slot, on=today - timedelta(days=i))
        await _attend(test_db, sess, m, st)

    pct = await members_service.attendance_pct_map(test_db, [m.id], today)
    assert pct[m.id] == 67


# ── Cancelled / unsent / outside window excluded ─────────────────────────────


@pytest.mark.asyncio
async def test_cancelled_session_excluded(test_db):
    """diliburkan session's attendance rows must not count either way."""
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)

    sent = await _session(test_db, slot, on=today - timedelta(days=1))
    await _attend(test_db, sent, m, "hadir")
    cancelled = await _session(test_db, slot, on=today - timedelta(days=2), status="diliburkan")
    await _attend(test_db, cancelled, m, "alpa")

    pct = await members_service.attendance_pct_map(test_db, [m.id], today)
    assert pct[m.id] == 100


@pytest.mark.asyncio
async def test_unsent_report_excluded(test_db):
    """A session still terjadwal/berlangsung (report not sent/locked) does
    not count, even though attendance rows already exist on it."""
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)

    sent = await _session(test_db, slot, on=today - timedelta(days=1))
    await _attend(test_db, sent, m, "hadir")
    open_sess = await _session(test_db, slot, on=today - timedelta(days=2), status="berlangsung")
    await _attend(test_db, open_sess, m, "alpa")

    pct = await members_service.attendance_pct_map(test_db, [m.id], today)
    assert pct[m.id] == 100


@pytest.mark.asyncio
async def test_outside_window_excluded(test_db):
    """A sent session older than 3 months must not count."""
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)

    in_window = await _session(test_db, slot, on=today - timedelta(days=1))
    await _attend(test_db, in_window, m, "hadir")
    too_old = await _session(test_db, slot, on=today - timedelta(days=200))
    await _attend(test_db, too_old, m, "alpa")

    pct = await members_service.attendance_pct_map(test_db, [m.id], today)
    assert pct[m.id] == 100


@pytest.mark.asyncio
async def test_no_sessions_gives_null(test_db):
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    m = await _member(test_db, level=level, program=program)
    pct = await members_service.attendance_pct_map(test_db, [m.id], club_today())
    assert pct[m.id] is None


@pytest.mark.asyncio
async def test_only_izin_sessions_give_null(test_db):
    """Edge case: if every sent session's row is izin, the countable total
    is 0, so the result is null, not 0/0 -> error or a stray 0%."""
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)
    sess = await _session(test_db, slot, on=today - timedelta(days=1))
    await _attend(test_db, sess, m, "izin")

    pct = await members_service.attendance_pct_map(test_db, [m.id], today)
    assert pct[m.id] is None


# ── Nonaktif still computed by BE ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_nonaktif_member_still_computed_by_backend(test_db):
    """Contract: BE computes attendance_pct for nonaktif too; FE shows "—"."""
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program, status="nonaktif")
    sess = await _session(test_db, slot, on=today - timedelta(days=1))
    await _attend(test_db, sess, m, "hadir")

    pct = await members_service.attendance_pct_map(test_db, [m.id], today)
    assert pct[m.id] == 100


# ── API shape: list + detail ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_endpoint_includes_attendance_pct(async_client, test_db, actor):  # noqa: F811 - pytest fixture imported from test_members
    headers, _ = await actor()
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)
    for i, st in enumerate(["alpa", "alpa", "alpa", "hadir"]):  # 1/4 = 25% < 80
        sess = await _session(test_db, slot, on=today - timedelta(days=i))
        await _attend(test_db, sess, m, st)

    res = await async_client.get(f"{API}?search={m.name}", headers=headers)
    assert res.status_code == 200, res.text
    item = next(i for i in res.json()["data"]["items"] if i["id"] == str(m.id))
    assert item["attendance_pct"] == 25


@pytest.mark.asyncio
async def test_detail_endpoint_includes_attendance_pct(async_client, test_db, actor):  # noqa: F811 - pytest fixture imported from test_members
    headers, _ = await actor()
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)
    sess = await _session(test_db, slot, on=today - timedelta(days=1))
    await _attend(test_db, sess, m, "hadir")

    res = await async_client.get(f"{API}/{m.id}", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["attendance_pct"] == 100


@pytest.mark.asyncio
async def test_list_batches_attendance_in_one_query_per_page(async_client, test_db, actor):  # noqa: F811 - pytest fixture imported from test_members
    """No N+1: attendance_pct_map must issue a flat query count regardless
    of how many members are on the page."""
    from sqlalchemy import event

    from tests.conftest import test_engine

    headers, _ = await actor()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    members = [await _member(test_db, level=level, program=program) for _ in range(5)]

    statements = []

    def _count(conn, cursor, statement, parameters, context, executemany, _acc=statements):
        _acc.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", _count)
    try:
        await members_service.attendance_pct_map(test_db, [m.id for m in members], club_today())
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", _count)

    assert len(statements) == 1, f"expected exactly one batched query, got {len(statements)}"


# ── Sabotage ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sabotage_izin_must_not_count_as_alpa_or_hadir(test_db):
    """Sabotage check: if izin were (wrongly) folded into the denominator as
    an absence, 1 hadir / (1 hadir + 1 izin) would read as 50%, not 100%."""
    today = club_today()
    level, program = await _mh_level(test_db), await _mh_program(test_db)
    slot = await _slot(test_db, program, level)
    m = await _member(test_db, level=level, program=program)
    sess1 = await _session(test_db, slot, on=today - timedelta(days=1))
    await _attend(test_db, sess1, m, "hadir")
    sess2 = await _session(test_db, slot, on=today - timedelta(days=2))
    await _attend(test_db, sess2, m, "izin")

    pct = await members_service.attendance_pct_map(test_db, [m.id], today)
    assert pct[m.id] == 100, "izin must be excluded from the ratio entirely, not counted as an absence"
