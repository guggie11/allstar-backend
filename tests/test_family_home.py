"""Beranda atlet/orang tua, Tahap A+B (kontrak beranda-atlet.md, beranda-tahapB.md) — /family/athletes/{id}/home."""
import uuid
from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import delete, func, select

from app.api.v1.registration.service import club_today
from app.api.v1.sessions import service as sessions_service
from app.core.training_seed import seed_training
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumCategory, CurriculumMaterial
from app.models.family import AthleteMeasurement, AthleteProfile, AthleteRace
from app.models.finance import (
    FinanceInvoice,
    FinancePaymentSubmission,
    FinancePaymentSubmissionInvoice,
)
from app.models.registration import Athlete, RegistrantProfile
from app.models.session import SessionAttendance, SessionScore, TrainingSession
from app.models.training import ClassLevel, Program, ProgramLevel, ProgramSlot, TrainingTier
from app.models.user import User

API = "/api/v1/family"


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("famhome-%@example.com"))))]
    coach_users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("famhomecoach-%@example.com"))))]
    level_ids = [r for r, in (await test_db.execute(select(ClassLevel.id).where(ClassLevel.name.like("FamHomeLvl %"))))]
    program_ids = [r for r, in (await test_db.execute(select(Program.id).where(Program.name.like("FamHomeProg %"))))]
    material_ids = [
        r for r, in (await test_db.execute(select(CurriculumMaterial.id).where(CurriculumMaterial.name.like("FamHomeMat %"))))
    ]
    sub_ids = [
        r for r, in (await test_db.execute(select(CurriculumCategory.id).where(CurriculumCategory.name.like("FamHomeSub %"))))
    ]
    cat_ids = [
        r for r, in (await test_db.execute(select(CurriculumCategory.id).where(CurriculumCategory.name.like("FamHomeCat %"))))
    ]
    athletes = [
        a for a, in (
            await test_db.execute(
                select(Athlete.id).where(Athlete.account_id.in_(users) | Athlete.level_id.in_(level_ids))
            )
        )
    ]
    slots = [s for s, in (await test_db.execute(select(ProgramSlot.id).where(ProgramSlot.program_id.in_(program_ids))))]
    sessions = [
        s for s, in (await test_db.execute(select(TrainingSession.id).where(TrainingSession.program_slot_id.in_(slots))))
    ]
    invoices = [i for i, in (await test_db.execute(select(FinanceInvoice.id).where(FinanceInvoice.athlete_id.in_(athletes))))]
    submissions = [
        s for s, in (
            await test_db.execute(
                select(FinancePaymentSubmission.id).where(FinancePaymentSubmission.family_root_user_id.in_(users))
            )
        )
    ]
    coach_profiles = [c for c, in (await test_db.execute(select(CoachProfile.id).where(CoachProfile.user_id.in_(coach_users))))]
    await test_db.execute(
        delete(FinancePaymentSubmissionInvoice).where(FinancePaymentSubmissionInvoice.submission_id.in_(submissions))
    )
    await test_db.execute(delete(FinancePaymentSubmission).where(FinancePaymentSubmission.id.in_(submissions)))
    await test_db.execute(delete(FinanceInvoice).where(FinanceInvoice.id.in_(invoices)))
    await test_db.execute(delete(SessionAttendance).where(SessionAttendance.session_id.in_(sessions)))
    await test_db.execute(delete(SessionScore).where(SessionScore.session_id.in_(sessions)))
    await test_db.execute(delete(TrainingSession).where(TrainingSession.id.in_(sessions)))
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(slots)))
    await test_db.execute(delete(AthleteMeasurement).where(AthleteMeasurement.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteRace).where(AthleteRace.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteProfile).where(AthleteProfile.athlete_id.in_(athletes)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(ProgramLevel).where(ProgramLevel.class_level_id.in_(level_ids)))
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id.in_(level_ids)))
    await test_db.execute(delete(Program).where(Program.id.in_(program_ids)))
    await test_db.execute(delete(CoachProfile).where(CoachProfile.id.in_(coach_profiles)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users + coach_users)))
    await test_db.execute(delete(User).where(User.id.in_(users + coach_users)))
    await test_db.execute(delete(CurriculumMaterial).where(CurriculumMaterial.id.in_(material_ids)))
    await test_db.execute(delete(CurriculumCategory).where(CurriculumCategory.id.in_(sub_ids)))
    await test_db.execute(delete(CurriculumCategory).where(CurriculumCategory.id.in_(cat_ids)))
    await test_db.commit()


def _name(prefix: str) -> str:
    return f"{prefix} {uuid.uuid4().hex[:8]}"


async def _level_program(test_db):
    await seed_training(test_db)
    tier = (await test_db.execute(select(TrainingTier).limit(1))).scalars().one()
    level = ClassLevel(id=uuid.uuid4(), name=_name("FamHomeLvl"), tier_id=tier.id, order_index=0, alias="FH1")
    test_db.add(level)
    await test_db.flush()
    program = Program(id=uuid.uuid4(), name=_name("FamHomeProg"), kind="regular", order_index=0, billed_monthly=True)
    test_db.add(program)
    await test_db.flush()
    test_db.add(ProgramLevel(program_id=program.id, class_level_id=level.id))
    await test_db.commit()
    await test_db.refresh(level)
    await test_db.refresh(program)
    return level, program


async def _coach(test_db) -> CoachProfile:
    from app.core.security import hash_password

    user = User(
        id=uuid.uuid4(), name="Coach Sandri", email=f"famhomecoach-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("P@ssw0rd!123"), status="active", is_verified=True,
    )
    test_db.add(user)
    await test_db.flush()
    profile = CoachProfile(id=uuid.uuid4(), user_id=user.id)
    test_db.add(profile)
    await test_db.commit()
    await test_db.refresh(profile)
    return profile


async def _parent_with_athlete(
    async_client, test_db, create_test_user, auth_headers, program, level=None, *, status="active", coach=None, **kw,
):
    email = f"famhome-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email)
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name=kw.pop("name", "Medina Qurani"),
        birth_date=kw.pop("birth_date", date(2016, 5, 2)), sex="P", experience="none", gear="advice",
        program_id=program.id, level_id=level.id if level else None, coach_profile_id=coach.id if coach else None,
        status=status, reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}", media_consent=False,
        decided_at=kw.pop("decided_at", None),
        **kw,
    )
    test_db.add(athlete)
    await test_db.commit()
    await test_db.refresh(athlete)
    headers = auth_headers(user)
    csrf = uuid.uuid4().hex
    async_client.cookies.set("csrf_token", csrf)
    headers["X-CSRF-Token"] = csrf
    return user, athlete, headers


async def _slot(test_db, program, level, weekday=0) -> ProgramSlot:
    slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=weekday, start_time=time(16, 0), end_time=time(18, 0),
        class_level_id=level.id,
    )
    test_db.add(slot)
    await test_db.commit()
    await test_db.refresh(slot)
    return slot


async def _session(test_db, slot, *, on, status="terkirim", start_time=None, end_time=None) -> TrainingSession:
    s = TrainingSession(
        id=uuid.uuid4(), program_slot_id=slot.id, date=on, class_level_id=slot.class_level_id,
        program_id=slot.program_id, start_time=start_time or slot.start_time, end_time=end_time or slot.end_time,
        venue_id=None, plan_session_id=None, status=status,
    )
    test_db.add(s)
    await test_db.commit()
    await test_db.refresh(s)
    return s


async def _attend(test_db, session, athlete, status) -> SessionAttendance:
    row = SessionAttendance(id=uuid.uuid4(), session_id=session.id, athlete_id=athlete.id, status=status)
    test_db.add(row)
    await test_db.commit()
    return row


async def _get(client, headers, athlete_id):
    return await client.get(f"{API}/athletes/{athlete_id}/home", headers=headers)


# ── Ownership ────────────────────────────────────────────────────────────────

async def test_another_familys_athlete_is_404(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, _ = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, program, level)
    _, _, other_headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, program, level)
    res = await _get(async_client, other_headers, athlete.id)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"


async def test_draft_athlete_is_404(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="draft",
    )
    res = await _get(async_client, headers, athlete.id)
    assert res.status_code == 404


# ── Header ───────────────────────────────────────────────────────────────────

async def test_header_has_level_program_coach_and_since(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    coach = await _coach(test_db)
    decided = club_today() - timedelta(days=200)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, coach=coach,
        decided_at=datetime.combine(decided, time(9, 0)),
    )
    res = await _get(async_client, headers, athlete.id)
    assert res.status_code == 200, res.text
    a = res.json()["data"]["athlete"]
    assert a["first_name"] == "Medina" and a["initials"] == "MQ"
    assert a["level"]["id"] == str(level.id) and a["level"]["alias"] == "FH1"
    assert a["program"]["id"] == str(program.id)
    assert a["coach"] == {"id": str(coach.id), "name": "Coach Sandri"}
    assert a["member_since"] is not None


async def test_header_level_program_coach_null_when_not_assigned(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level=None, status="pending",
    )
    res = await _get(async_client, headers, athlete.id)
    assert res.status_code == 200, res.text
    a = res.json()["data"]["athlete"]
    assert a["level"] is None and a["coach"] is None
    assert a["program"]["id"] == str(program.id)


# ── Status gate (pending/trial) ──────────────────────────────────────────────

@pytest.mark.parametrize("status", ["pending", "trial"])
async def test_pending_and_trial_gate_kpis_and_hours(
    async_client, test_db, create_test_user, auth_headers, status,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level=None, status=status,
    )
    res = await _get(async_client, headers, athlete.id)
    body = res.json()["data"]
    assert body["gated"] is True
    assert body["kpis"] is None
    assert body["hours_week"] is None
    # Measurement/payment/health are plain profile/billing data — contract
    # only names KPIs as hidden, so these stay populated (even if empty).
    assert body["measurement"] is not None
    assert body["payment"] is not None
    assert body["health"] is not None
    # Tahap B: report_sessions/next_week are training data too — null while
    # gated, same posture as kpis/hours_week.
    assert body["report_sessions"] is None
    assert body["next_week"] is None
    assert body["materials_scored"] == 0
    assert body["materials_total"] is None


async def test_active_member_is_not_gated(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    res = await _get(async_client, headers, athlete.id)
    body = res.json()["data"]
    assert body["gated"] is False
    assert body["kpis"] is not None
    assert body["hours_week"] is not None


# ── KPIs: sesi bulan ini ──────────────────────────────────────────────────────

async def test_sessions_month_kpi_excludes_izin_and_diliburkan(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot_a = await _slot(test_db, program, level, weekday=0)
    slot_b = await _slot(test_db, program, level, weekday=1)
    slot_c = await _slot(test_db, program, level, weekday=2)
    slot_d = await _slot(test_db, program, level, weekday=3)
    today = club_today()
    month_start = today.replace(day=1)

    hadir = await _session(test_db, slot_a, on=month_start)
    await _attend(test_db, hadir, athlete, "hadir")
    telat = await _session(test_db, slot_b, on=today)
    await _attend(test_db, telat, athlete, "telat")
    izin = await _session(test_db, slot_c, on=month_start)
    await _attend(test_db, izin, athlete, "izin")  # excluded entirely
    libur = await _session(test_db, slot_d, on=month_start, status="diliburkan")
    await _attend(test_db, libur, athlete, "hadir")  # session itself excluded

    res = await _get(async_client, headers, athlete.id)
    kpis = res.json()["data"]["kpis"]
    assert kpis["sessions_month_attended"] == 2
    assert kpis["sessions_month_total"] == 2  # izin + diliburkan both excluded


async def test_sessions_last_month_do_not_count(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot = await _slot(test_db, program, level)
    today = club_today()
    last_month_day = (today.replace(day=1) - timedelta(days=1))
    old = await _session(test_db, slot, on=last_month_day)
    await _attend(test_db, old, athlete, "hadir")

    res = await _get(async_client, headers, athlete.id)
    kpis = res.json()["data"]["kpis"]
    assert kpis["sessions_month_attended"] == 0
    assert kpis["sessions_month_total"] == 0


async def test_sessions_month_kpi_only_counts_terkirim_sessions(
    async_client, test_db, create_test_user, auth_headers,
):
    """Review fix (BLOCKING #1): a session not yet sent (terjadwal/berlangsung)
    must not move sessions_month_attended/total even though its attendance
    row says hadir — same rule as members_service.attendance_pct_map, which
    only ever counts TrainingSession.status == "terkirim"."""
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot_sent = await _slot(test_db, program, level, weekday=0)
    slot_unsent = await _slot(test_db, program, level, weekday=1)
    today = club_today()
    month_start = today.replace(day=1)

    sent = await _session(test_db, slot_sent, on=month_start, status="terkirim")
    await _attend(test_db, sent, athlete, "hadir")
    unsent = await _session(test_db, slot_unsent, on=month_start, status="berlangsung")
    await _attend(test_db, unsent, athlete, "hadir")  # must NOT count yet

    res = await _get(async_client, headers, athlete.id)
    kpis = res.json()["data"]["kpis"]
    assert kpis["sessions_month_attended"] == 1
    assert kpis["sessions_month_total"] == 1

    # Once the coach sends the report, the same row counts.
    unsent.status = "terkirim"
    await test_db.commit()
    res = await _get(async_client, headers, athlete.id)
    kpis = res.json()["data"]["kpis"]
    assert kpis["sessions_month_attended"] == 2
    assert kpis["sessions_month_total"] == 2


# ── KPIs: lomba diikuti & kehadiran 3 bulan ──────────────────────────────────

async def test_races_this_year_counts_only_current_year(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    this_year = club_today().year
    test_db.add_all([
        AthleteRace(
            id=uuid.uuid4(), athlete_id=athlete.id, name="Kejuaraan A", name_key="kejuaraan-a",
            race_date=date(this_year, 1, 10), location=None,
        ),
        AthleteRace(
            id=uuid.uuid4(), athlete_id=athlete.id, name="Kejuaraan B", name_key="kejuaraan-b",
            race_date=date(this_year - 1, 6, 1), location=None,
        ),
    ])
    await test_db.commit()

    res = await _get(async_client, headers, athlete.id)
    assert res.json()["data"]["kpis"]["races_this_year"] == 1


async def test_attendance_3mo_pct_matches_members_service_rule(
    async_client, test_db, create_test_user, auth_headers,
):
    from app.api.v1.members.service import attendance_pct_map

    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot = await _slot(test_db, program, level)
    today = club_today()
    for i, st in enumerate(["hadir", "hadir", "alpa"]):
        sess = await _session(test_db, slot, on=today - timedelta(days=i + 1))
        await _attend(test_db, sess, athlete, st)

    expected = (await attendance_pct_map(test_db, [athlete.id], today))[athlete.id]
    res = await _get(async_client, headers, athlete.id)
    assert res.json()["data"]["kpis"]["attendance_3mo_pct"] == expected == 67


async def test_attendance_3mo_pct_null_when_no_countable_session(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    res = await _get(async_client, headers, athlete.id)
    assert res.json()["data"]["kpis"]["attendance_3mo_pct"] is None


# ── Jam latihan minggu ini ───────────────────────────────────────────────────

async def test_hours_week_sums_only_hadir_telat_this_week(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot1 = await _slot(test_db, program, level, weekday=0)
    slot2 = await _slot(test_db, program, level, weekday=1)
    slot3 = await _slot(test_db, program, level, weekday=2)
    slot4 = await _slot(test_db, program, level, weekday=3)
    today = club_today()
    monday = today - timedelta(days=today.weekday())

    s1 = await _session(test_db, slot1, on=monday, start_time=time(16, 0), end_time=time(18, 0))
    await _attend(test_db, s1, athlete, "hadir")
    s2 = await _session(test_db, slot2, on=min(monday + timedelta(days=2), today), start_time=time(9, 0), end_time=time(10, 30))
    await _attend(test_db, s2, athlete, "telat")
    s3 = await _session(test_db, slot3, on=monday, start_time=time(8, 0), end_time=time(9, 0))
    await _attend(test_db, s3, athlete, "alpa")  # not counted
    before_week = await _session(test_db, slot4, on=monday - timedelta(days=1), start_time=time(8, 0), end_time=time(9, 0))
    await _attend(test_db, before_week, athlete, "hadir")  # outside the week

    res = await _get(async_client, headers, athlete.id)
    hw = res.json()["data"]["hours_week"]
    assert len(hw["bars"]) == 7
    assert hw["week_start"] == monday.isoformat()
    assert hw["total_hours"] == pytest.approx(3.5)


# ── Komposisi tubuh ───────────────────────────────────────────────────────────

async def test_measurement_empty_state(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    res = await _get(async_client, headers, athlete.id)
    m = res.json()["data"]["measurement"]
    assert m == {"has_data": False, "latest": None, "trend": []}


async def test_measurement_trend_is_last_6_distinct_months(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    rows = [
        AthleteMeasurement(id=uuid.uuid4(), athlete_id=athlete.id, measured_on=date(2026, m, 10), weight_hg=int(260 + m))
        for m in range(1, 8)  # Jan..Jul 2026: 7 distinct months
    ]
    test_db.add_all(rows)
    await test_db.commit()

    res = await _get(async_client, headers, athlete.id)
    m = res.json()["data"]["measurement"]
    assert m["has_data"] is True
    assert len(m["trend"]) == 6
    assert m["trend"][0]["date"] == "2026-02-10"  # oldest of Jan..Jul dropped
    assert m["trend"][-1]["date"] == "2026-07-10"
    assert m["latest"]["date"] == "2026-07-10"


# ── Pembayaran ────────────────────────────────────────────────────────────────

def _invoice(athlete, program, level, *, period_month, amount=350000, due_day=10, status="belum"):
    return FinanceInvoice(
        id=uuid.uuid4(), athlete_id=athlete.id, period_month=period_month, program_id=program.id,
        class_level_id=level.id, amount=amount, due_date=date(period_month.year, period_month.month, due_day),
        status=status,
    )


async def test_payment_none_when_no_invoice_yet(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    res = await _get(async_client, headers, athlete.id)
    p = res.json()["data"]["payment"]
    assert p == {"has_invoice": False, "status": "none", "amount": None, "due_date": None, "reject_reason": None, "next_due": None}


async def test_payment_lunas_this_month(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    month_start = club_today().replace(day=1)
    inv = _invoice(athlete, program, level, period_month=month_start, status="lunas")
    test_db.add(inv)
    await test_db.commit()

    res = await _get(async_client, headers, athlete.id)
    p = res.json()["data"]["payment"]
    assert p["has_invoice"] is True and p["status"] == "lunas" and p["amount"] == 350000


async def test_payment_menunggu_when_submission_pending(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    user, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    month_start = club_today().replace(day=1)
    inv = _invoice(athlete, program, level, period_month=month_start)
    test_db.add(inv)
    await test_db.flush()
    sub = FinancePaymentSubmission(
        id=uuid.uuid4(), family_root_user_id=user.id, submitted_by=user.id, sender_name="Hendra",
        transfer_date=club_today(), total_amount=inv.amount, reference="IURAN-MQ", proof_content_type="image/jpeg",
        proof_ext="jpg", proof_size_bytes=10, status="menunggu",
    )
    test_db.add(sub)
    await test_db.flush()
    inv.pending_submission_id = sub.id
    test_db.add(FinancePaymentSubmissionInvoice(submission_id=sub.id, invoice_id=inv.id))
    await test_db.commit()

    res = await _get(async_client, headers, athlete.id)
    assert res.json()["data"]["payment"]["status"] == "menunggu"


async def test_payment_terlambat_and_reject_reason_and_next_due(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    user, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    today = club_today()
    # Current month: overdue (due_day far in the past relative to today).
    month_start = today.replace(day=1)
    overdue = _invoice(athlete, program, level, period_month=month_start, due_day=1)
    overdue.due_date = today - timedelta(days=1)
    test_db.add(overdue)
    await test_db.flush()
    sub = FinancePaymentSubmission(
        id=uuid.uuid4(), family_root_user_id=user.id, submitted_by=user.id, sender_name="Hendra",
        transfer_date=today, total_amount=overdue.amount, reference="IURAN-MQ", proof_content_type="image/jpeg",
        proof_ext="jpg", proof_size_bytes=10, status="ditolak", reject_reason="Kurang Rp 50.000",
    )
    test_db.add(sub)
    await test_db.flush()
    test_db.add(FinancePaymentSubmissionInvoice(submission_id=sub.id, invoice_id=overdue.id))

    # A future month's invoice, still `belum` — this is the "next due".
    future_month = date(month_start.year + 1, 1, 1) if month_start.month == 12 else date(month_start.year, month_start.month + 1, 1)
    future = _invoice(athlete, program, level, period_month=future_month, due_day=10)
    test_db.add(future)
    await test_db.commit()

    res = await _get(async_client, headers, athlete.id)
    p = res.json()["data"]["payment"]
    assert p["status"] == "terlambat"
    assert p["reject_reason"] == "Kurang Rp 50.000"
    assert p["next_due"] == future.due_date.isoformat()


# ── Data kesehatan ────────────────────────────────────────────────────────────

async def test_health_incomplete_by_default(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
        allergy="Udang", health_condition=None,
    )
    res = await _get(async_client, headers, athlete.id)
    h = res.json()["data"]["health"]
    assert h["allergy"] == "Udang"
    assert h["complete"] is False


async def test_health_complete_when_blood_type_and_doctor_filled(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    test_db.add(AthleteProfile(athlete_id=athlete.id, blood_type="O", doctor="dr. Rani"))
    await test_db.commit()

    res = await _get(async_client, headers, athlete.id)
    h = res.json()["data"]["health"]
    assert h["complete"] is True
    assert h["blood_type"] == "O" and h["doctor"] == "dr. Rani"


# ── Perf (review): one /home call must not re-load the athlete ──────────────

async def test_home_query_count_has_a_ceiling(async_client, test_db, create_test_user, auth_headers):
    """Review fix (BLOCKING #2, Tahap A): `_measurement` used to call
    `family_service.get_measurements`, which re-ran `_own_athlete`
    (family_root_id + db.get(Athlete, ...)) on top of get_athlete_home's
    own, identical call — a logically redundant second ownership check on
    every /home request.

    Review fix B1 (Tahap B, BLOCKING): Tahap B's new sections raised the
    cold count from 57 (Tahap A) to 169, and the root cause measured by
    the reviewer was NOT mainly ensure_week's own club-wide slot scan
    (that cost is real but roughly constant — see the dedicated
    `test_next_week_runs_ensure_week_only_when_week_has_no_sessions`
    below) but `_payment` (+29), `_report_sessions` (+35) and `_next_week`
    (+17, excluding ensure_week itself) each loading full TrainingSession/
    FinanceInvoice ORM rows: TrainingSession.program/.class_level
    (models/session.py) and FinanceInvoice.athlete/.program/.class_level
    (models/finance.py) are all `lazy="selectin"`, and selectin does NOT
    consult the identity map — every NEW query returning TrainingSession/
    FinanceInvoice rows re-fires the whole Program -> ClassLevel ->
    CoachProfile -> (programs/disciplines/certifications/assisted_levels/
    user) chain from scratch, even though this same athlete's own chain
    was already loaded once by `_header`. The fix (in this file only — no
    model or `family/service.py` change): `_payment` and `_report_sessions`
    now `select()` only the scalar columns actually read instead of the
    mapped entity; `_next_week` no longer calls
    `family_service._athlete_sessions` (same reason — full ORM rows) but a
    lean column query with the exact same roster rule (`_next_week_sessions`,
    proven equal to /family/schedule by
    `test_next_week_sessions_match_family_schedule_for_same_window`).

    Measured TWICE on the SAME fresh session (not the shared `test_db`
    fixture, whose identity map already holds this athlete and would hide
    most of a cold load's cost): the FIRST call is cold (nothing in this
    session's identity map yet, and the "next week" window has no
    TrainingSession rows yet so `ensure_week` actually runs) — 169 SELECTs
    before this fix, 99 after. The SECOND call on that same session is
    warm (the athlete's own chain is already in the identity map, and
    `ensure_week` is skipped per review fix S1 since the week now has
    sessions) — 127 before, 54 after. Both ceilings are asserted below,
    exact (not a margin): a margin big enough to feel comfortable would
    also hide the regression this test exists to catch.
    """
    from sqlalchemy import event

    from tests.conftest import TestSessionLocal, test_engine

    level, program = await _level_program(test_db)
    coach = await _coach(test_db)
    user, athlete, _headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, coach=coach, status="active",
    )
    slot = await _slot(test_db, program, level)
    today = club_today()
    sess = await _session(test_db, slot, on=today.replace(day=1))
    await _attend(test_db, sess, athlete, "hadir")
    test_db.add(AthleteMeasurement(id=uuid.uuid4(), athlete_id=athlete.id, measured_on=today, weight_hg=300))
    inv = _invoice(athlete, program, level, period_month=today.replace(day=1), status="lunas")
    test_db.add(inv)
    await test_db.commit()

    statements: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany, _acc=statements):
        _acc.append(statement)

    import app.api.v1.family.home_service as home_service_module

    # A brand-new session (not the shared `test_db` fixture): its identity
    # map starts cold, same as a real request's session. Call it TWICE on
    # the same session: the first call is the cold (first-ever-request)
    # cost, the second is the warm (repeat-request) cost once this
    # athlete's chain and the generated week are already in the identity
    # map / already exist in the DB.
    event.listen(test_engine.sync_engine, "before_cursor_execute", _count)
    try:
        async with TestSessionLocal() as fresh_db:
            fresh_user = await fresh_db.get(User, user.id)
            await home_service_module.get_athlete_home(fresh_db, fresh_user, athlete.id)
            cold_count = len(statements)
            statements.clear()
            await home_service_module.get_athlete_home(fresh_db, fresh_user, athlete.id)
            warm_count = len(statements)
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", _count)

    # Tahap B review (B1, BLOCKING): cold 169 -> 99, warm 127 -> 54 after
    # this fix. Ceilings are exact (not a margin): a margin big enough to
    # feel comfortable would also hide the very selectin-chain regression
    # this test exists to catch.
    assert cold_count <= 99, f"GET /home (cold, first request) ran {cold_count} SELECTs, expected <= 99"
    assert warm_count <= 54, f"GET /home (warm, repeat request) ran {warm_count} SELECTs, expected <= 54"


# ── Tahap B: subtitle_days ────────────────────────────────────────────────────

async def test_subtitle_days_lists_distinct_weekdays_of_the_athletes_program(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    await _slot(test_db, program, level, weekday=0)  # Senin
    await _slot(test_db, program, level, weekday=3)  # Kamis
    res = await _get(async_client, headers, athlete.id)
    assert res.json()["data"]["subtitle_days"] == ["Sen", "Kam"]


async def test_subtitle_days_empty_when_no_slots(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    res = await _get(async_client, headers, athlete.id)
    assert res.json()["data"]["subtitle_days"] == []


# ── Tahap B: Report sesi ──────────────────────────────────────────────────────

async def _material(test_db, tier, *, is_active=True) -> CurriculumMaterial:
    cat = CurriculumCategory(id=uuid.uuid4(), parent_id=None, code=f"famhome-{uuid.uuid4().hex[:8]}", name=_name("FamHomeCat"))
    test_db.add(cat)
    await test_db.flush()
    sub = CurriculumCategory(id=uuid.uuid4(), parent_id=cat.id, code=f"famhome-sub-{uuid.uuid4().hex[:8]}", name=_name("FamHomeSub"))
    test_db.add(sub)
    await test_db.flush()
    material = CurriculumMaterial(
        id=uuid.uuid4(), subcategory_id=sub.id, tier_id=tier.id, name=_name("FamHomeMat"), is_active=is_active,
    )
    test_db.add(material)
    await test_db.commit()
    await test_db.refresh(material)
    return material


async def _score(test_db, session, athlete, material, score: int) -> SessionScore:
    row = SessionScore(id=uuid.uuid4(), session_id=session.id, athlete_id=athlete.id, material_id=material.id, score=score)
    test_db.add(row)
    await test_db.commit()
    return row


async def test_report_sessions_only_terkirim_and_attended_newest_three(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    coach = await _coach(test_db)
    from app.models.training import ClassLevelCoach
    test_db.add(ClassLevelCoach(class_level_id=level.id, coach_profile_id=coach.id, position=1))
    await test_db.commit()
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, coach=coach, status="active",
    )
    slot = await _slot(test_db, program, level)
    today = club_today()

    # 4 sent+attended sessions: only the newest 3 should show, oldest first.
    dates = [today - timedelta(days=d) for d in (40, 30, 20, 10)]
    sessions = []
    for d in dates:
        s = await _session(test_db, slot, on=d, status="terkirim")
        await _attend(test_db, s, athlete, "hadir")
        sessions.append(s)
    # Not sent yet — must be excluded even though hadir.
    unsent = await _session(test_db, slot, on=today - timedelta(days=5), status="berlangsung")
    await _attend(test_db, unsent, athlete, "hadir")
    # Sent but izin — must be excluded (not "attended").
    izin_sess = await _session(test_db, slot, on=today - timedelta(days=3), status="terkirim")
    await _attend(test_db, izin_sess, athlete, "izin")

    res = await _get(async_client, headers, athlete.id)
    report = res.json()["data"]["report_sessions"]
    assert [r["session_id"] for r in report] == [str(sessions[1].id), str(sessions[2].id), str(sessions[3].id)]
    assert report[-1]["date"] == dates[-1].isoformat()
    assert report[0]["coach_name"] == "Coach Sandri"


async def test_report_session_trend_up_down_new(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    tier = (await test_db.execute(select(TrainingTier).where(TrainingTier.id == level.tier_id))).scalars().one()
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot = await _slot(test_db, program, level)
    today = club_today()
    mat_a = await _material(test_db, tier)
    mat_b = await _material(test_db, tier)

    s1 = await _session(test_db, slot, on=today - timedelta(days=20), status="terkirim")
    await _attend(test_db, s1, athlete, "hadir")
    await _score(test_db, s1, athlete, mat_a, 3)

    s2 = await _session(test_db, slot, on=today - timedelta(days=10), status="terkirim")
    await _attend(test_db, s2, athlete, "telat")
    await _score(test_db, s2, athlete, mat_a, 4)  # up vs s1
    await _score(test_db, s2, athlete, mat_b, 2)  # new (first score ever)

    s3 = await _session(test_db, slot, on=today, status="terkirim")
    await _attend(test_db, s3, athlete, "hadir")
    await _score(test_db, s3, athlete, mat_a, 4)  # same vs s2
    await _score(test_db, s3, athlete, mat_b, 1)  # down vs s2

    res = await _get(async_client, headers, athlete.id)
    report = res.json()["data"]["report_sessions"]
    assert len(report) == 3

    items2 = {i["material_id"]: i for i in report[1]["items"]}
    assert items2[str(mat_a.id)]["trend"] == "up" and items2[str(mat_a.id)]["delta"] == 1
    assert items2[str(mat_b.id)]["trend"] == "new" and items2[str(mat_b.id)]["delta"] is None

    items3 = {i["material_id"]: i for i in report[2]["items"]}
    assert items3[str(mat_a.id)]["trend"] == "same" and items3[str(mat_a.id)]["delta"] == 0
    assert items3[str(mat_b.id)]["trend"] == "down" and items3[str(mat_b.id)]["delta"] == -1

    data = res.json()["data"]
    assert data["materials_scored"] == 2  # mat_a, mat_b: distinct materials ever scored
    assert data["materials_total"] >= 2


async def test_report_session_note_blank_normalized_to_null(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot = await _slot(test_db, program, level)
    today = club_today()
    blank = await _session(test_db, slot, on=today - timedelta(days=10), status="terkirim")
    await _attend(test_db, blank, athlete, "hadir")
    blank.note = "   "
    filled = await _session(test_db, slot, on=today, status="terkirim")
    await _attend(test_db, filled, athlete, "hadir")
    filled.note = "Semangat sekali hari ini"
    await test_db.commit()

    res = await _get(async_client, headers, athlete.id)
    report = res.json()["data"]["report_sessions"]
    by_id = {r["session_id"]: r for r in report}
    assert by_id[str(blank.id)]["note"] is None
    assert by_id[str(filled.id)]["note"] == "Semangat sekali hari ini"


async def test_report_sessions_empty_when_no_sent_session_yet(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    res = await _get(async_client, headers, athlete.id)
    data = res.json()["data"]
    assert data["report_sessions"] == []
    assert data["materials_scored"] == 0


async def test_materials_total_null_without_level(async_client, test_db, create_test_user, auth_headers):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level=None, status="active",
    )
    res = await _get(async_client, headers, athlete.id)
    assert res.json()["data"]["materials_total"] is None


async def test_materials_total_excludes_inactive_materials(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    tier = (await test_db.execute(select(TrainingTier).where(TrainingTier.id == level.tier_id))).scalars().one()
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    before = (
        await test_db.execute(
            select(func.count()).select_from(CurriculumMaterial)
            .where(CurriculumMaterial.tier_id == tier.id, CurriculumMaterial.is_active.is_(True))
        )
    ).scalar_one()
    await _material(test_db, tier, is_active=True)
    await _material(test_db, tier, is_active=False)

    res = await _get(async_client, headers, athlete.id)
    assert res.json()["data"]["materials_total"] == before + 1


# ── Tahap B: Jadwal minggu depan ──────────────────────────────────────────────

async def test_next_week_window_is_the_wib_week_after_this_one(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot = await _slot(test_db, program, level, weekday=0)
    today = club_today()
    this_monday = today - timedelta(days=today.weekday())
    next_monday = this_monday + timedelta(days=7)
    # Review fix S1: /home no longer unconditionally regenerates the week
    # (ensure_week only runs when the week has zero sessions at all), so
    # this session is created directly rather than relied on to be
    # lazily generated by the GET itself — see the dedicated S1 tests
    # below for ensure_week's own gating behaviour.
    await _session(test_db, slot, on=next_monday)

    res = await _get(async_client, headers, athlete.id)
    nw = res.json()["data"]["next_week"]
    assert nw["start"] == next_monday.isoformat()
    assert nw["end"] == (next_monday + timedelta(days=6)).isoformat()
    assert any(s["date"] == next_monday.isoformat() and s["kind"] == "regular" and s["label"] == "Reguler" for s in nw["sessions"])


async def test_next_week_libur_session_carries_cancel_reason(
    async_client, test_db, create_test_user, auth_headers,
):
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot = await _slot(test_db, program, level, weekday=1)
    today = club_today()
    this_monday = today - timedelta(days=today.weekday())
    next_tuesday = this_monday + timedelta(days=8)
    libur = await _session(test_db, slot, on=next_tuesday, status="diliburkan")
    libur.cancel_reason = "Natal"
    await test_db.commit()

    res = await _get(async_client, headers, athlete.id)
    nw = res.json()["data"]["next_week"]
    row = next(s for s in nw["sessions"] if s["date"] == next_tuesday.isoformat())
    assert row["kind"] == "libur" and row["label"] == "Libur" and row["cancel_reason"] == "Natal"


async def test_next_week_bersama_kind_for_non_billed_monthly_program(
    async_client, test_db, create_test_user, auth_headers,
):
    await seed_training(test_db)
    tier = (await test_db.execute(select(TrainingTier).limit(1))).scalars().one()
    level = ClassLevel(id=uuid.uuid4(), name=_name("FamHomeLvl"), tier_id=tier.id, order_index=0)
    test_db.add(level)
    await test_db.flush()
    program = Program(id=uuid.uuid4(), name=_name("FamHomeProg"), kind="regular", order_index=0, billed_monthly=False)
    test_db.add(program)
    await test_db.flush()
    test_db.add(ProgramLevel(program_id=program.id, class_level_id=level.id))
    await test_db.commit()
    await test_db.refresh(level)
    await test_db.refresh(program)

    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    slot = await _slot(test_db, program, level, weekday=0)
    today = club_today()
    this_monday = today - timedelta(days=today.weekday())
    next_monday = this_monday + timedelta(days=7)
    # Review fix S1: see test_next_week_window_is_the_wib_week_after_this_one.
    await _session(test_db, slot, on=next_monday)

    res = await _get(async_client, headers, athlete.id)
    nw = res.json()["data"]["next_week"]
    assert any(s["kind"] == "bersama" and s["label"] == "Bersama" for s in nw["sessions"])


# ── Review B1: _next_week's lean query vs /family/schedule's roster rule ─────

async def test_next_week_sessions_match_family_schedule_for_same_window(
    async_client, test_db, create_test_user, auth_headers,
):
    """Review fix B1: `home_service._next_week_sessions` is a lean-column
    reimplementation of `family_service._athlete_sessions`'s roster rule
    (own program, own level or the slot's \"semua level\" i.e. NULL) rather
    than a call into it (which would reload full TrainingSession ORM rows
    and re-trigger the model's selectin chain) — this proves the two never
    disagree for the same athlete and the same next-week window.
    """
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    # One slot pinned to this athlete's own level, one "semua level" slot
    # (class_level_id NULL) — both should count for this athlete under the
    # shared roster rule. Sessions are created directly (not via the GET
    # itself): review fix S1 means ensure_week may no-op here if the week
    # was already generated by an earlier test (club-wide, idempotent).
    today = club_today()
    this_monday = today - timedelta(days=today.weekday())
    next_monday = this_monday + timedelta(days=7)
    next_thursday = next_monday + timedelta(days=3)
    slot = await _slot(test_db, program, level, weekday=0)
    other_slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=3, start_time=time(18, 0), end_time=time(19, 0),
        class_level_id=None,
    )
    test_db.add(other_slot)
    await test_db.commit()
    await test_db.refresh(other_slot)
    await _session(test_db, slot, on=next_monday)
    await _session(test_db, other_slot, on=next_thursday)

    res = await _get(async_client, headers, athlete.id)
    assert res.status_code == 200, res.text
    nw = res.json()["data"]["next_week"]
    home_sessions = sorted((s["date"], s["start"]) for s in nw["sessions"])
    assert len(home_sessions) == 2  # sanity: both slots actually produced a session

    sched_res = await async_client.get(
        f"{API}/schedule", params={"from": nw["start"], "to": nw["end"]}, headers=headers,
    )
    assert sched_res.status_code == 200, sched_res.text
    sched_sessions = sorted(
        (item["date"], item["start"])
        for item in sched_res.json()["data"]["sessions"]
        if item["athlete_id"] == str(athlete.id)
    )
    assert home_sessions == sched_sessions


# ── Review S1: ensure_week only runs when the week has no sessions yet ──────

async def test_next_week_runs_ensure_week_only_when_week_has_no_sessions(
    async_client, test_db, create_test_user, auth_headers, monkeypatch,
):
    """Review fix S1: `sessions_service.ensure_week` INSERTs + commits +
    takes row locks inside this GET, and scans every ACTIVE program slot
    club-wide — paying for that on every /home request is wasteful once a
    week has already been generated. The first call (week genuinely empty)
    must still generate it; the second call for the SAME week must not
    invoke ensure_week again at all.
    """
    level, program = await _level_program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, program, level, status="active",
    )
    await _slot(test_db, program, level, weekday=0)
    today = club_today()
    this_monday = today - timedelta(days=today.weekday())
    next_monday = this_monday + timedelta(days=7)
    next_sunday = next_monday + timedelta(days=6)

    # Force a genuinely empty week: other tests in this file may already
    # have made ensure_week generate the club's seeded-program sessions
    # for this same real-world week (ensure_week is idempotent and
    # club-wide) — without this, "the week starts empty" would not hold
    # and this test would not actually exercise the first-call path.
    await test_db.execute(
        delete(TrainingSession).where(TrainingSession.date >= next_monday, TrainingSession.date <= next_sunday)
    )
    await test_db.commit()

    original = sessions_service.ensure_week
    calls: list[date] = []

    async def _spy(db, monday):
        calls.append(monday)
        return await original(db, monday)

    monkeypatch.setattr(sessions_service, "ensure_week", _spy)

    res1 = await _get(async_client, headers, athlete.id)
    assert res1.status_code == 200, res1.text
    assert calls == [next_monday], "first call: week was empty, ensure_week must run"
    assert any(s["date"] == next_monday.isoformat() for s in res1.json()["data"]["next_week"]["sessions"])

    res2 = await _get(async_client, headers, athlete.id)
    assert res2.status_code == 200, res2.text
    assert calls == [next_monday], "second call: week already has sessions, ensure_week must NOT run again"
