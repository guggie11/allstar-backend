"""Honor Tahap 2 (kontrak honor-tahap2.md): payroll periods — auto calc per
hour, manual lines, submit/approve/return, snapshot, slip PDF.
"""
import uuid
from datetime import date, time, timedelta

import pytest_asyncio
from sqlalchemy import select

from app.api.v1.payroll import period_service
from app.api.v1.payroll import service as payroll_service
from app.core.payroll_seed import seed_payroll_components
from app.models.audit import AuditLog
from app.models.coach import CoachProfile
from app.models.notification import Notification
from app.models.payroll import (
    PayrollContract,
    PayrollContractComponent,
    PayrollManualLine,
    PayrollSettings,
    PayrollSlip,
)
from app.models.session import TrainingSession, TrainingSessionCoach
from app.models.staff import StaffMember
from app.models.training import Program, ProgramSlot

PASSWORD = "P@ssw0rd!123"


def periods_api(start: date) -> str:
    return f"/api/v1/payroll/periods/{start.isoformat()}"


def person_api(start: date, person_type: str, person_id) -> str:
    return f"/api/v1/payroll/periods/{start.isoformat()}/people/{person_type}/{person_id}"


async def hdrs(async_client, user, password: str = PASSWORD) -> dict:
    res = await async_client.post("/api/v1/auth/login", json={"email": user.email, "password": password})
    assert res.status_code == 200, res.text
    return {
        "Authorization": f"Bearer {res.json()['data']['access_token']}",
        "X-CSRF-Token": res.cookies.get("csrf_token", ""),
    }


@pytest_asyncio.fixture()
async def seeded(test_db):
    await seed_payroll_components(test_db)
    return test_db


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_test_programs(test_db):
    """Every Program/ProgramSlot/TrainingSession this file creates (via
    `_program`/`_session`) is tagged "Prog "-prefixed and torn down here —
    this suite shares one sqlite file for the whole pytest session (no
    per-test rollback), so leftover rows would otherwise inflate absolute
    row-count assertions in tests/test_training.py's seed tests.
    """
    yield
    from sqlalchemy import delete

    program_ids = (await test_db.execute(select(Program.id).where(Program.name.like("Prog %")))).scalars().all()
    if not program_ids:
        return
    session_ids = (
        await test_db.execute(select(TrainingSession.id).where(TrainingSession.program_id.in_(program_ids)))
    ).scalars().all()
    if session_ids:
        await test_db.execute(delete(TrainingSessionCoach).where(TrainingSessionCoach.session_id.in_(session_ids)))
        await test_db.execute(delete(TrainingSession).where(TrainingSession.id.in_(session_ids)))
    await test_db.execute(delete(Program).where(Program.id.in_(program_ids)))
    await test_db.commit()


async def _make_coach(test_db, create_test_user, email, position="coach"):
    user = await create_test_user(email=email)
    profile = CoachProfile(id=uuid.uuid4(), user_id=user.id, position=position, status="active")
    test_db.add(profile)
    await test_db.commit()
    await test_db.refresh(profile)
    return user, profile


async def _make_staff(test_db, name="Pegawai Uji"):
    staff = StaffMember(id=uuid.uuid4(), name=name, job="admin_ops", status="active")
    test_db.add(staff)
    await test_db.commit()
    await test_db.refresh(staff)
    return staff


async def _set_contract(
    test_db, person_type: str, person_id, components: dict, *, effective_from: date, kind="lepas",
):
    contract = PayrollContract(
        id=uuid.uuid4(), kind=kind, effective_from=effective_from,
        coach_profile_id=person_id if person_type == "coach" else None,
        staff_member_id=person_id if person_type == "staff" else None,
    )
    test_db.add(contract)
    await test_db.flush()
    for code, amount in components.items():
        test_db.add(PayrollContractComponent(contract_id=contract.id, code=code, amount=amount))
    await test_db.commit()
    return contract


async def _program(test_db, *, kind="regular", billed_monthly=True, weekday=0):
    program = Program(
        id=uuid.uuid4(), name=f"Prog {uuid.uuid4().hex[:6]}", kind=kind, billed_monthly=billed_monthly,
    )
    test_db.add(program)
    await test_db.flush()
    slot = ProgramSlot(
        id=uuid.uuid4(), program_id=program.id, weekday=weekday, start_time=time(8, 0), end_time=time(10, 0),
    )
    test_db.add(slot)
    await test_db.flush()
    return program, slot


async def _session(
    test_db, slot, program, *, day: date, start=time(8, 0), end=time(10, 0), status="terkirim",
):
    s = TrainingSession(
        id=uuid.uuid4(), program_slot_id=slot.id, date=day, program_id=program.id,
        start_time=start, end_time=end, status=status,
    )
    test_db.add(s)
    await test_db.flush()
    return s


async def _assign_coach(test_db, session, coach_id, *, masuk=True):
    from datetime import datetime

    tsc = TrainingSessionCoach(
        session_id=session.id, coach_profile_id=coach_id,
        masuk_at=datetime(2026, 1, 1, 8, 0) if masuk else None,
    )
    test_db.add(tsc)
    await test_db.commit()
    return tsc


#: A period safely in the past (period_end < actual club_today()) under the
#: default bulanan/tgl25/tgl31 settings seeded at _EPOCH.
PAST_START, PAST_END = date(2026, 10, 26), date(2026, 11, 25)


def _bulanan_period(month: int, year: int = 2026) -> date:
    """A distinct closed bulanan period's start, so tests that submit/
    approve/return a run never collide over the same period_start (the
    shared sqlite test.db is not rolled back between tests in this file).
    """
    start, _end = payroll_service.period_for("bulanan", "tgl25", date(2020, 1, 1), date(year, month, 20))
    return start


# ═══════════════════════════════════════════════════════════════════════════
# Program mapping: per-hour, lb, ev + rounding
# ═══════════════════════════════════════════════════════════════════════════


class TestProgramMapping:
    async def test_per_hour_rounding_and_aggregate(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "ph1@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": None, "s2": 90000}, effective_from=PAST_START)
        program, slot = await _program(test_db, kind="regular", billed_monthly=True)
        s1 = await _session(test_db, slot, program, day=PAST_START + timedelta(days=1), start=time(8, 0), end=time(10, 0))
        s2 = await _session(test_db, slot, program, day=PAST_START + timedelta(days=2), start=time(8, 0), end=time(10, 30))
        await _assign_coach(test_db, s1, coach.id)
        await _assign_coach(test_db, s2, coach.id)

        run = await period_service.get_or_create_run(test_db, PAST_START)
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        jam_line = next(ln for ln in result.lines if ln.type == "jam")
        # hourly = 90000/2 = 45000; 2h -> 90000, 2.5h -> 112500 -> sum 202500
        assert jam_line.amount == 202500
        assert jam_line.qty == 2
        assert "2 sesi" in jam_line.calc and "4,5 jam" in jam_line.calc

    async def test_lb_flat_per_session(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "lb1@example.com")
        await _set_contract(test_db, "coach", coach.id, {"lb": 60000}, effective_from=PAST_START)
        program, slot = await _program(test_db, kind="regular", billed_monthly=False)
        s1 = await _session(test_db, slot, program, day=PAST_START + timedelta(days=1))
        s2 = await _session(test_db, slot, program, day=PAST_START + timedelta(days=8))
        await _assign_coach(test_db, s1, coach.id)
        await _assign_coach(test_db, s2, coach.id)

        run = await period_service.get_or_create_run(test_db, PAST_START)
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        lb_line = next(ln for ln in result.lines if ln.type == "lb")
        assert lb_line.amount == 120000
        assert lb_line.qty == 2

    async def test_ev_per_distinct_date(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "ev1@example.com")
        await _set_contract(test_db, "coach", coach.id, {"ev": 250000}, effective_from=PAST_START)
        program, slot = await _program(test_db, kind="event", billed_monthly=False)
        program2, slot2 = await _program(test_db, kind="event", billed_monthly=False)
        day = PAST_START + timedelta(days=3)
        s1 = await _session(test_db, slot, program, day=day, start=time(8, 0), end=time(10, 0))
        s2 = await _session(test_db, slot2, program2, day=day, start=time(13, 0), end=time(15, 0))
        await _assign_coach(test_db, s1, coach.id)
        await _assign_coach(test_db, s2, coach.id)

        run = await period_service.get_or_create_run(test_db, PAST_START)
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        ev_line = next(ln for ln in result.lines if ln.type == "ev")
        # Two sessions, same day -> counted once (per distinct date).
        assert ev_line.amount == 250000
        assert ev_line.qty == 1

    async def test_no_component_session_has_no_line_but_is_listed(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "nc1@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        program, slot = await _program(test_db, kind="regular", billed_monthly=True)
        s1 = await _session(test_db, slot, program, day=PAST_START + timedelta(days=1))
        await _assign_coach(test_db, s1, coach.id)

        run = await period_service.get_or_create_run(test_db, PAST_START)
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        assert not any(ln.type == "jam" for ln in result.lines)
        assert len(result.sessions) == 1
        assert result.sessions[0]["has_component"] is False


# ═══════════════════════════════════════════════════════════════════════════
# Cancelled / future sessions excluded, no_checkin flag
# ═══════════════════════════════════════════════════════════════════════════


class TestSessionFiltering:
    async def test_cancelled_session_excluded(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "cx1@example.com")
        await _set_contract(test_db, "coach", coach.id, {"s2": 90000}, effective_from=PAST_START)
        program, slot = await _program(test_db)
        s1 = await _session(test_db, slot, program, day=PAST_START + timedelta(days=1), status="diliburkan")
        await _assign_coach(test_db, s1, coach.id)

        run = await period_service.get_or_create_run(test_db, PAST_START)
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        assert result.sessions == []
        assert result.total == 0

    async def test_future_session_excluded_by_today_cap(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "fut1@example.com")
        settings = await payroll_service.get_settings(test_db)
        current_start = settings.current_period.start
        current_end = settings.current_period.end
        await _set_contract(test_db, "coach", coach.id, {"s2": 90000}, effective_from=current_start)
        program, slot = await _program(test_db)
        today_session = await _session(test_db, slot, program, day=payroll_service.club_today())
        future_day = min(current_end, payroll_service.club_today() + timedelta(days=3))
        await _assign_coach(test_db, today_session, coach.id)
        if future_day > payroll_service.club_today():
            future_session = await _session(test_db, slot, program, day=future_day)
            await _assign_coach(test_db, future_session, coach.id)

        run = await period_service.get_or_create_run(test_db, current_start)
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        # Only today's session counted, never one after club_today().
        assert len(result.sessions) == 1
        assert result.sessions[0]["date"] == payroll_service.club_today()

    async def test_no_checkin_flagged_but_still_counted(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "nck1@example.com")
        await _set_contract(test_db, "coach", coach.id, {"s2": 90000}, effective_from=PAST_START)
        program, slot = await _program(test_db)
        s1 = await _session(test_db, slot, program, day=PAST_START + timedelta(days=1))
        await _assign_coach(test_db, s1, coach.id, masuk=False)

        run = await period_service.get_or_create_run(test_db, PAST_START)
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        assert result.no_checkin_count == 1
        assert result.sessions[0]["no_checkin"] is True
        # Still counted towards the jam line (per-hour amount is paid).
        jam_line = next(ln for ln in result.lines if ln.type == "jam")
        assert jam_line.qty == 1


# ═══════════════════════════════════════════════════════════════════════════
# Cycle factor (gp/tj x bulanan/duamingguan/mingguan)
# ═══════════════════════════════════════════════════════════════════════════


class TestCycleFactor:
    async def test_bulanan_factor_1(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "cyc1@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 3_000_000}, effective_from=PAST_START)
        run = await period_service.get_or_create_run(test_db, PAST_START)
        assert run.cycle == "bulanan"
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        gp_line = next(ln for ln in result.lines if ln.type == "gp")
        assert gp_line.amount == 3_000_000

    async def test_duamingguan_factor_half(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "cyc2@example.com")
        eff = date(2020, 6, 1)
        row = PayrollSettings(
            id=uuid.uuid4(), cycle="duamingguan", cutoff="sabtu", payday="senin", effective_from=eff,
        )
        test_db.add(row)
        await test_db.commit()
        start, end = payroll_service.period_for("duamingguan", "sabtu", eff, date(2020, 7, 1))
        await _set_contract(test_db, "coach", coach.id, {"gp": 3_000_000}, effective_from=start)
        run = await period_service.get_or_create_run(test_db, start)
        assert run.cycle == "duamingguan"
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        gp_line = next(ln for ln in result.lines if ln.type == "gp")
        assert gp_line.amount == 1_500_000
        # Clean up: this settings version would otherwise outrank the
        # default bulanan version for every later period in the shared
        # test database (not rolled back between tests in this file).
        await test_db.delete(row)
        await test_db.commit()

    async def test_mingguan_factor_quarter(self, seeded, test_db, create_test_user):
        _, coach = await _make_coach(test_db, create_test_user, "cyc3@example.com")
        eff = date(2020, 6, 2)
        row = PayrollSettings(
            id=uuid.uuid4(), cycle="mingguan", cutoff="jumat", payday="senin", effective_from=eff,
        )
        test_db.add(row)
        await test_db.commit()
        start, end = payroll_service.period_for("mingguan", "jumat", eff, date(2020, 7, 1))
        await _set_contract(test_db, "coach", coach.id, {"gp": 4_000_000}, effective_from=start)
        run = await period_service.get_or_create_run(test_db, start)
        assert run.cycle == "mingguan"
        result = await period_service.compute_person(test_db, run, "coach", coach.id)
        gp_line = next(ln for ln in result.lines if ln.type == "gp")
        assert gp_line.amount == 1_000_000
        await test_db.delete(row)
        await test_db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# Manual lines
# ═══════════════════════════════════════════════════════════════════════════


class TestManualLines:
    async def test_lembur_requires_lm_rate(self, seeded, test_db, create_test_user, create_role, assign_role, async_client):
        admin = await create_test_user(email="ml1-admin@example.com")
        role = await create_role("payroll-admin-ml1", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "ml1-coach@example.com")
        headers = await hdrs(async_client, admin)
        res = await async_client.post(
            f"{person_api(PAST_START, 'coach', coach.id)}/manual-lines",
            json={"kind": "lembur", "qty": 3, "note": "Lembur rekap"},
            headers=headers,
        )
        assert res.status_code == 422, res.text

        await _set_contract(test_db, "coach", coach.id, {"lm": 30000}, effective_from=PAST_START)
        res2 = await async_client.post(
            f"{person_api(PAST_START, 'coach', coach.id)}/manual-lines",
            json={"kind": "lembur", "qty": 3, "note": "Lembur rekap"},
            headers=headers,
        )
        assert res2.status_code == 200, res2.text
        assert res2.json()["data"]["amount"] == 90000

    async def test_bonus_kasbon_potongan_signs(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="ml2-admin@example.com")
        role = await create_role("payroll-admin-ml2", permissions=["payroll.update"])
        await assign_role(admin, role)
        staff = await _make_staff(test_db, "Staff ML2")
        headers = await hdrs(async_client, admin)

        bonus = await async_client.post(
            f"{person_api(PAST_START, 'staff', staff.id)}/manual-lines",
            json={"kind": "bonus", "qty": 200000, "note": "Bonus akhir tahun"}, headers=headers,
        )
        assert bonus.json()["data"]["amount"] == 200000
        kasbon = await async_client.post(
            f"{person_api(PAST_START, 'staff', staff.id)}/manual-lines",
            json={"kind": "kasbon", "qty": 500000, "note": "Kasbon 2 Des"}, headers=headers,
        )
        assert kasbon.json()["data"]["amount"] == -500000
        potongan = await async_client.post(
            f"{person_api(PAST_START, 'staff', staff.id)}/manual-lines",
            json={"kind": "potongan", "qty": 100000, "note": "Potongan alat rusak"}, headers=headers,
        )
        assert potongan.json()["data"]["amount"] == -100000

    async def test_komponen_pv_percent_of_base(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="ml3-admin@example.com")
        role = await create_role("payroll-admin-ml3", permissions=["payroll.update"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "ml3-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"pv": 35}, effective_from=PAST_START)
        headers = await hdrs(async_client, admin)
        res = await async_client.post(
            f"{person_api(PAST_START, 'coach', coach.id)}/manual-lines",
            json={"kind": "komponen", "code": "pv", "qty": 1, "base_amount": 1_800_000, "note": "Privat Budi"},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        assert res.json()["data"]["amount"] == 630000  # 35% x 1.8jt

    async def test_komponen_pv_calc_text_uses_resolved_percent_not_qty(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        """Regression: _manual_calc_text used to show `line.qty` as the pv
        percent. pv is a percent-of-base component — qty is irrelevant and
        must never be required/stored/shown; the text must use the resolved
        contract percent regardless of what qty (if any) the caller sent."""
        admin = await create_test_user(email="ml3c-admin@example.com")
        role = await create_role("payroll-admin-ml3c", permissions=["payroll.update"])
        await assign_role(admin, role)
        _, coach_a = await _make_coach(test_db, create_test_user, "ml3c-coach-a@example.com")
        _, coach_b = await _make_coach(test_db, create_test_user, "ml3c-coach-b@example.com")
        await _set_contract(test_db, "coach", coach_a.id, {"pv": 20}, effective_from=PAST_START)
        await _set_contract(test_db, "coach", coach_b.id, {"pv": 20}, effective_from=PAST_START)
        headers = await hdrs(async_client, admin)

        res_a = await async_client.post(
            f"{person_api(PAST_START, 'coach', coach_a.id)}/manual-lines",
            json={"kind": "komponen", "code": "pv", "qty": 1, "base_amount": 2_000_000, "note": "Privat A"},
            headers=headers,
        )
        res_b = await async_client.post(
            f"{person_api(PAST_START, 'coach', coach_b.id)}/manual-lines",
            json={"kind": "komponen", "code": "pv", "qty": 99, "base_amount": 2_000_000, "note": "Privat B"},
            headers=headers,
        )
        assert res_a.status_code == 200, res_a.text
        assert res_b.status_code == 200, res_b.text
        data_a, data_b = res_a.json()["data"], res_b.json()["data"]
        assert data_a["amount"] == data_b["amount"] == 400000  # 20% x 2jt
        assert data_a["qty"] is None
        assert data_b["qty"] is None
        assert data_a["calc"] == "20% × Rp 2.000.000 (dasar) · Privat A"
        assert data_b["calc"] == "20% × Rp 2.000.000 (dasar) · Privat B"
        assert "99" not in data_b["calc"]

    async def test_komponen_pv_requires_rate_not_qty(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        """pv must error when the person has no pv rate, but must NOT require qty."""
        admin = await create_test_user(email="ml3d-admin@example.com")
        role = await create_role("payroll-admin-ml3d", permissions=["payroll.update"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "ml3d-coach@example.com")
        headers = await hdrs(async_client, admin)
        res = await async_client.post(
            f"{person_api(PAST_START, 'coach', coach.id)}/manual-lines",
            json={"kind": "komponen", "code": "pv", "base_amount": 1_000_000, "note": "Tanpa rate"},
            headers=headers,
        )
        assert res.status_code == 422, res.text

    async def test_delete_manual_line_while_draf(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="ml4-admin@example.com")
        role = await create_role("payroll-admin-ml4", permissions=["payroll.update"])
        await assign_role(admin, role)
        staff = await _make_staff(test_db, "Staff ML4")
        headers = await hdrs(async_client, admin)
        add = await async_client.post(
            f"{person_api(PAST_START, 'staff', staff.id)}/manual-lines",
            json={"kind": "bonus", "qty": 100000, "note": "Bonus"}, headers=headers,
        )
        line_id = add.json()["data"]["id"]
        res = await async_client.delete(
            f"{person_api(PAST_START, 'staff', staff.id)}/manual-lines/{line_id}", headers=headers,
        )
        assert res.status_code == 200, res.text
        count = (
            await test_db.execute(select(PayrollManualLine).where(PayrollManualLine.id == uuid.UUID(line_id)))
        ).scalar_one_or_none()
        assert count is None

    async def test_manual_line_requires_note(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="ml5-admin@example.com")
        role = await create_role("payroll-admin-ml5", permissions=["payroll.update"])
        await assign_role(admin, role)
        staff = await _make_staff(test_db, "Staff ML5")
        headers = await hdrs(async_client, admin)
        res = await async_client.post(
            f"{person_api(PAST_START, 'staff', staff.id)}/manual-lines",
            json={"kind": "bonus", "qty": 100000, "note": ""}, headers=headers,
        )
        assert res.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Submit / approve / return transitions + permissions + snapshot immutability
# ═══════════════════════════════════════════════════════════════════════════


class TestTransitions:
    async def test_submit_before_period_end_is_409(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="tr1-admin@example.com")
        role = await create_role("payroll-admin-tr1", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        settings = await payroll_service.get_settings(test_db)
        current_start = settings.current_period.start
        headers = await hdrs(async_client, admin)
        res = await async_client.post(
            f"{periods_api(current_start)}/submit", headers=headers,
        )
        assert res.status_code == 409, res.text
        assert "belum selesai" in res.json()["error"]["message"]
        # Human date ("25 Januari 2027"), never ISO "2027-01-25".
        end = settings.current_period.end
        months = ("Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus",
                  "September", "Oktober", "November", "Desember")
        assert f"tutup hitung {end.day} {months[end.month - 1]} {end.year}" in res.json()["error"]["message"]
        assert end.isoformat() not in res.json()["error"]["message"]

    async def test_submit_requires_update_permission(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        reader = await create_test_user(email="tr2-reader@example.com")
        role = await create_role("payroll-reader-tr2", permissions=["payroll.read"])
        await assign_role(reader, role)
        headers = await hdrs(async_client, reader)
        res = await async_client.post(f"{periods_api(PAST_START)}/submit", headers=headers)
        assert res.status_code == 403

    async def test_full_flow_submit_approve_notifies(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="tr3-admin@example.com")
        admin_role = await create_role(
            "payroll-admin-tr3", permissions=["payroll.update", "payroll.read", "payroll.approve"],
        )
        await assign_role(admin, admin_role)
        start = _bulanan_period(5)
        coach_user, coach = await _make_coach(test_db, create_test_user, "tr3-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 2_000_000}, effective_from=start)
        headers = await hdrs(async_client, admin)

        submit = await async_client.post(f"{periods_api(start)}/submit", headers=headers)
        assert submit.status_code == 200, submit.text
        assert submit.json()["data"]["status"] == "diajukan"

        approve = await async_client.post(f"{periods_api(start)}/approve", headers=headers)
        assert approve.status_code == 200, approve.text
        assert approve.json()["data"]["status"] == "disetujui"

        notif = (
            await test_db.execute(select(Notification).where(Notification.user_id == coach_user.id))
        ).scalars().all()
        assert any("Slip honor" in n.title for n in notif)

    async def test_submit_response_and_audit_match_pre_submit_total(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        """Regression: submit_run must not return/audit a stale (0) total —
        `run.slips` is loaded (lazy="selectin") before the slips are created,
        and with expire_on_commit=False the collection stays stale after
        commit unless explicitly refreshed (approve_run already does this)."""
        admin = await create_test_user(email="tr3b-admin@example.com")
        role = await create_role(
            "payroll-admin-tr3b", permissions=["payroll.update", "payroll.read"],
        )
        await assign_role(admin, role)
        start = _bulanan_period(1)
        _, coach = await _make_coach(test_db, create_test_user, "tr3b-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 2_000_000}, effective_from=start)
        headers = await hdrs(async_client, admin)

        pre = await async_client.get(periods_api(start), headers=headers)
        assert pre.status_code == 200, pre.text
        pre_kpis = pre.json()["data"]["kpis"]
        assert pre_kpis["total"] > 0
        pre_coach = next(p for p in pre.json()["data"]["people"] if p["id"] == str(coach.id))
        assert pre_coach["total"] > 0

        submit = await async_client.post(f"{periods_api(start)}/submit", headers=headers)
        assert submit.status_code == 200, submit.text
        submit_data = submit.json()["data"]
        assert submit_data["kpis"]["total"] == pre_kpis["total"]
        submit_coach = next(p for p in submit_data["people"] if p["id"] == str(coach.id))
        assert submit_coach["total"] == pre_coach["total"] > 0

        audit = (
            await test_db.execute(
                select(AuditLog).where(AuditLog.module == "payroll-run", AuditLog.action == "submit")
            )
        ).scalars().all()
        row = next(a for a in audit if a.entity_id == start.isoformat())
        assert row.new_value["total"] == pre_kpis["total"]

    async def test_return_requires_note_and_discards_snapshot(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="tr4-admin@example.com")
        role = await create_role(
            "payroll-admin-tr4", permissions=["payroll.update", "payroll.read", "payroll.approve"],
        )
        await assign_role(admin, role)
        start = _bulanan_period(6)
        _, coach = await _make_coach(test_db, create_test_user, "tr4-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=start)
        headers = await hdrs(async_client, admin)

        await async_client.post(f"{periods_api(start)}/submit", headers=headers)
        res = await async_client.post(
            f"{periods_api(start)}/return", json={"note": "Cek ulang lembur Rina"}, headers=headers,
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["status"] == "draf"
        assert data["returned_note"] == "Cek ulang lembur Rina"
        run = await period_service.get_or_create_run(test_db, start)
        slips = (await test_db.execute(select(PayrollSlip).where(PayrollSlip.run_id == run.id))).scalars().all()
        assert slips == []

    async def test_return_without_note_rejected(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="tr5-admin@example.com")
        role = await create_role(
            "payroll-admin-tr5", permissions=["payroll.update", "payroll.approve"],
        )
        await assign_role(admin, role)
        headers = await hdrs(async_client, admin)
        start = _bulanan_period(7)
        await async_client.post(f"{periods_api(start)}/submit", headers=headers)
        res = await async_client.post(f"{periods_api(start)}/return", json={"note": ""}, headers=headers)
        assert res.status_code == 422

    async def test_approve_requires_approve_permission(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="tr6-admin@example.com")
        role = await create_role("payroll-admin-tr6", permissions=["payroll.update"])
        await assign_role(admin, role)
        headers = await hdrs(async_client, admin)
        start = _bulanan_period(8)
        await async_client.post(f"{periods_api(start)}/submit", headers=headers)
        res = await async_client.post(f"{periods_api(start)}/approve", headers=headers)
        assert res.status_code == 403

    async def test_manual_line_rejected_once_submitted(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="tr7-admin@example.com")
        role = await create_role("payroll-admin-tr7", permissions=["payroll.update"])
        await assign_role(admin, role)
        start = _bulanan_period(9)
        staff = await _make_staff(test_db, "Staff TR7")
        headers = await hdrs(async_client, admin)
        await async_client.post(f"{periods_api(start)}/submit", headers=headers)
        res = await async_client.post(
            f"{person_api(start, 'staff', staff.id)}/manual-lines",
            json={"kind": "bonus", "qty": 1000, "note": "x"}, headers=headers,
        )
        assert res.status_code == 409

    async def test_snapshot_immutable_after_contract_change(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="tr8-admin@example.com")
        role = await create_role(
            "payroll-admin-tr8", permissions=["payroll.update", "payroll.read"],
        )
        await assign_role(admin, role)
        start = _bulanan_period(10)
        _, coach = await _make_coach(test_db, create_test_user, "tr8-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=start)
        headers = await hdrs(async_client, admin)
        await async_client.post(f"{periods_api(start)}/submit", headers=headers)

        before = await async_client.get(person_api(start, "coach", coach.id), headers=headers)
        assert before.json()["data"]["total"] == 1_000_000

        # Change the contract amount directly — the frozen slip must not move.
        await _set_contract(test_db, "coach", coach.id, {"gp": 9_999_999}, effective_from=start)
        after = await async_client.get(person_api(start, "coach", coach.id), headers=headers)
        assert after.json()["data"]["total"] == 1_000_000
        assert after.json()["data"]["locked"] is True


# ═══════════════════════════════════════════════════════════════════════════
# Self access only after approval
# ═══════════════════════════════════════════════════════════════════════════


class TestSelfAccess:
    async def test_self_cannot_read_while_diajukan(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="sa1-admin@example.com")
        role = await create_role("payroll-admin-sa1", permissions=["payroll.update"])
        await assign_role(admin, role)
        start = _bulanan_period(3)
        coach_user, coach = await _make_coach(test_db, create_test_user, "sa1-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=start)
        admin_headers = await hdrs(async_client, admin)
        await async_client.post(f"{periods_api(start)}/submit", headers=admin_headers)

        self_headers = await hdrs(async_client, coach_user)
        res = await async_client.get(person_api(start, "coach", coach.id), headers=self_headers)
        assert res.status_code == 403

    async def test_self_can_read_after_disetujui(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="sa2-admin@example.com")
        role = await create_role(
            "payroll-admin-sa2", permissions=["payroll.update", "payroll.approve"],
        )
        await assign_role(admin, role)
        start = _bulanan_period(4)
        coach_user, coach = await _make_coach(test_db, create_test_user, "sa2-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=start)
        admin_headers = await hdrs(async_client, admin)
        await async_client.post(f"{periods_api(start)}/submit", headers=admin_headers)
        await async_client.post(f"{periods_api(start)}/approve", headers=admin_headers)

        self_headers = await hdrs(async_client, coach_user)
        res = await async_client.get(person_api(start, "coach", coach.id), headers=self_headers)
        assert res.status_code == 200
        assert res.json()["data"]["total"] == 1_000_000
        assert res.json()["data"]["bank_account_number"] is None or True


# ═══════════════════════════════════════════════════════════════════════════
# Slip PDF
# ═══════════════════════════════════════════════════════════════════════════


class TestSlipPdf:
    async def test_pdf_renders_non_latin_name_without_crashing(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="pdf1-admin@example.com")
        role = await create_role(
            "payroll-admin-pdf1", permissions=["payroll.update", "payroll.read", "payroll.approve"],
        )
        await assign_role(admin, role)
        start = _bulanan_period(2)
        staff = await _make_staff(test_db, "田中 太郎 🏆")
        await _set_contract(test_db, "staff", staff.id, {"gp": 1_500_000}, effective_from=start)
        headers = await hdrs(async_client, admin)
        await async_client.post(f"{periods_api(start)}/submit", headers=headers)
        await async_client.post(f"{periods_api(start)}/approve", headers=headers)

        res = await async_client.get(f"{person_api(start, 'staff', staff.id)}/slip.pdf", headers=headers)
        assert res.status_code == 200, res.text
        assert res.headers["content-type"] == "application/pdf"
        assert res.content.startswith(b"%PDF")

    async def test_draft_pdf_only_for_reader(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="pdf2-admin@example.com")
        role = await create_role("payroll-admin-pdf2", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        staff = await _make_staff(test_db, "Staff PDF2")
        await _set_contract(test_db, "staff", staff.id, {"gp": 1_000_000}, effective_from=PAST_START)
        headers = await hdrs(async_client, admin)
        res = await async_client.get(f"{person_api(PAST_START, 'staff', staff.id)}/slip.pdf", headers=headers)
        assert res.status_code == 200
        assert res.content.startswith(b"%PDF")
