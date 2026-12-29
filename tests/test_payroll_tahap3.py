"""Honor Tahap 3 (kontrak honor-tahap3.md): self honor (/payroll/me),
corrections, admin accept/reject, submit guard.
"""
import uuid
from datetime import date, timedelta

import pytest_asyncio
from sqlalchemy import select

from app.core.payroll_seed import seed_payroll_components
from app.models.notification import Notification
from app.models.payroll import PayrollManualLine, PayrollRun
from tests.test_payroll_periods import (
    PAST_START,
    _assign_coach,
    _bulanan_period,
    _cleanup_test_programs,  # noqa: F401  (autouse fixture)
    _make_coach,
    _make_staff,
    _program,
    _session,
    _set_contract,
    hdrs,
    periods_api,
    person_api,
)

ME_API = "/api/v1/payroll/me"


def me_period_api(start: date) -> str:
    return f"{ME_API}/periods/{start.isoformat()}"


def corrections_api(start: date, correction_id) -> str:
    return f"{periods_api(start)}/corrections/{correction_id}"


@pytest_asyncio.fixture()
async def seeded(test_db):
    await seed_payroll_components(test_db)
    return test_db


# ═══════════════════════════════════════════════════════════════════════════
# GET /payroll/me — not linked, draft == admin numbers, IDOR
# ═══════════════════════════════════════════════════════════════════════════


class TestMe:
    async def test_not_linked_is_404(self, seeded, test_db, create_test_user, async_client):
        user = await create_test_user(email="me1-plain@example.com")
        headers = await hdrs(async_client, user)
        res = await async_client.get(ME_API, headers=headers)
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "PAYROLL_NOT_LINKED"

    async def test_draft_total_matches_admin_view(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="me2-admin@example.com")
        role = await create_role("payroll-admin-me2", permissions=["payroll.read"])
        await assign_role(admin, role)
        coach_user, coach = await _make_coach(test_db, create_test_user, "me2-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 2_000_000}, effective_from=PAST_START)

        admin_headers = await hdrs(async_client, admin)
        admin_res = await async_client.get(person_api(PAST_START, "coach", coach.id), headers=admin_headers)
        assert admin_res.status_code == 200, admin_res.text
        admin_total = admin_res.json()["data"]["total"]
        assert admin_total == 2_000_000

        self_headers = await hdrs(async_client, coach_user)
        me_res = await async_client.get(ME_API, headers=self_headers)
        assert me_res.status_code == 200, me_res.text
        data = me_res.json()["data"]
        assert data["person_type"] == "coach"
        assert data["id"] == str(coach.id)
        # The seeded contract starts at PAST_START; find that exact period row.
        row = next((p for p in data["periods"] if p["start"] == PAST_START.isoformat()), None)
        assert row is not None
        assert row["total"] == admin_total

        me_period_res = await async_client.get(me_period_api(PAST_START), headers=self_headers)
        assert me_period_res.status_code == 200, me_period_res.text
        assert me_period_res.json()["data"]["total"] == admin_total
        assert me_period_res.json()["data"]["locked"] is False

    async def test_self_cannot_see_another_persons_me(
        self, seeded, test_db, create_test_user, async_client,
    ):
        """IDOR: /payroll/me always resolves from the caller's own token —
        there is no person_id to tamper with, and coach A's own coach_user
        session must never resolve to coach B's data."""
        _, coach_a = await _make_coach(test_db, create_test_user, "me3-a@example.com")
        coach_b_user, coach_b = await _make_coach(test_db, create_test_user, "me3-b@example.com")
        await _set_contract(test_db, "coach", coach_a.id, {"gp": 1_000_000}, effective_from=PAST_START)
        await _set_contract(test_db, "coach", coach_b.id, {"gp": 5_000_000}, effective_from=PAST_START)

        headers_b = await hdrs(async_client, coach_b_user)
        res = await async_client.get(ME_API, headers=headers_b)
        assert res.status_code == 200
        assert res.json()["data"]["id"] == str(coach_b.id)
        assert res.json()["data"]["id"] != str(coach_a.id)


    async def test_staff_linked_account_can_use_me_and_corrections(
        self, seeded, test_db, create_test_user, async_client,
    ):
        staff_user = await create_test_user(email="me4-staff@example.com")
        staff = await _make_staff(test_db, "Pegawai Me4")
        staff.user_id = staff_user.id
        await test_db.commit()
        await _set_contract(test_db, "staff", staff.id, {"gp": 1_500_000}, effective_from=PAST_START)

        headers = await hdrs(async_client, staff_user)
        res = await async_client.get(ME_API, headers=headers)
        assert res.status_code == 200, res.text
        assert res.json()["data"]["person_type"] == "staff"
        assert res.json()["data"]["id"] == str(staff.id)

        correction = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "lainnya", "text": "Koreksi pegawai"},
            headers=headers,
        )
        assert correction.status_code == 200, correction.text

    async def test_get_me_does_not_create_runs_for_past_periods(
        self, seeded, test_db, create_test_user, async_client,
    ):
        """GET /payroll/me lists the current period + up to 12 previous ones
        (contract §Who/access). Only the CURRENT period may be created
        lazily (same rule as the admin period view) — a GET must never
        persist a `payroll_runs` row for a past period just because it was
        listed (period_service.get_me / _transient_run).
        """
        coach_user, coach = await _make_coach(test_db, create_test_user, "gm1-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=date(2020, 1, 1))
        headers = await hdrs(async_client, coach_user)

        before = set((await test_db.execute(select(PayrollRun.period_start))).scalars().all())
        res = await async_client.get(ME_API, headers=headers)
        assert res.status_code == 200, res.text
        after = set((await test_db.execute(select(PayrollRun.period_start))).scalars().all())

        periods = res.json()["data"]["periods"]
        assert len(periods) > 1  # otherwise this test proves nothing
        current_start = date.fromisoformat(periods[0]["start"])
        new_rows = after - before
        assert new_rows <= {current_start}, f"GET /payroll/me created payroll_runs rows for past periods: {new_rows - {current_start}}"


# ═══════════════════════════════════════════════════════════════════════════
# Corrections: create/limits/state guards
# ═══════════════════════════════════════════════════════════════════════════


class TestCorrectionCreate:
    async def test_create_while_draf_and_notifies_payroll_update(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="cc1-admin@example.com")
        role = await create_role("payroll-admin-cc1", permissions=["payroll.update"])
        await assign_role(admin, role)
        coach_user, coach = await _make_coach(test_db, create_test_user, "cc1-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)

        self_headers = await hdrs(async_client, coach_user)
        res = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "tidak_tercatat", "text": "Sesi Sabtu saya tidak masuk slip."},
            headers=self_headers,
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["status"] == "menunggu"
        assert data["kind"] == "tidak_tercatat"

        notif = (
            await test_db.execute(select(Notification).where(Notification.user_id == admin.id))
        ).scalars().all()
        assert any("Koreksi honor" in n.title for n in notif)

    async def test_create_requires_text(
        self, seeded, test_db, create_test_user, async_client,
    ):
        coach_user, coach = await _make_coach(test_db, create_test_user, "cc2-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        self_headers = await hdrs(async_client, coach_user)
        res = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "lainnya", "text": ""},
            headers=self_headers,
        )
        assert res.status_code == 422

    async def test_create_blocked_once_submitted(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="cc3-admin@example.com")
        role = await create_role("payroll-admin-cc3", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        start = _bulanan_period(5, year=2024)
        coach_user, coach = await _make_coach(test_db, create_test_user, "cc3-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=start)
        admin_headers = await hdrs(async_client, admin)
        submit = await async_client.post(f"{periods_api(start)}/submit", headers=admin_headers)
        assert submit.status_code == 200, submit.text

        self_headers = await hdrs(async_client, coach_user)
        res = await async_client.post(
            f"{me_period_api(start)}/corrections",
            json={"kind": "lainnya", "text": "Harusnya masih bisa dikoreksi?"},
            headers=self_headers,
        )
        assert res.status_code == 409

    async def test_create_rejects_session_outside_period(
        self, seeded, test_db, create_test_user, async_client,
    ):
        coach_user, coach = await _make_coach(test_db, create_test_user, "cc4-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"s2": 90000}, effective_from=PAST_START)
        program, slot = await _program(test_db)
        # A session dated well before PAST_START — not part of that period.
        outside = await _session(test_db, slot, program, day=PAST_START - timedelta(days=60))
        await _assign_coach(test_db, outside, coach.id)

        self_headers = await hdrs(async_client, coach_user)
        res = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "durasi_salah", "text": "x", "session_id": str(outside.id)},
            headers=self_headers,
        )
        assert res.status_code == 422

    async def test_max_ten_pending_per_person_per_period(
        self, seeded, test_db, create_test_user, async_client,
    ):
        coach_user, coach = await _make_coach(test_db, create_test_user, "cc5-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        self_headers = await hdrs(async_client, coach_user)
        for i in range(10):
            res = await async_client.post(
                f"{me_period_api(PAST_START)}/corrections",
                json={"kind": "lainnya", "text": f"Koreksi {i}"},
                headers=self_headers,
            )
            assert res.status_code == 200, res.text
        res11 = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "lainnya", "text": "Koreksi ke-11"},
            headers=self_headers,
        )
        assert res11.status_code == 422
        assert res11.json()["error"]["code"] == "PAYROLL_CORRECTION_LIMIT"


class TestSessionLink:
    """SessionRowOut carries `session_id` so the FE correction form can send
    the real session picked from the list (kontrak honor-tahap3.md
    §Corrections) — and CorrectionOut echoes that session's date/program so
    the admin KOREKSI block can show it without re-parsing `session_label`.
    """

    async def test_session_id_listed_and_correction_echoes_session_info(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="sl1-admin@example.com")
        role = await create_role("payroll-admin-sl1", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        coach_user, coach = await _make_coach(test_db, create_test_user, "sl1-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"s2": 90000}, effective_from=PAST_START)
        program, slot = await _program(test_db)
        session = await _session(test_db, slot, program, day=PAST_START + timedelta(days=2))
        await _assign_coach(test_db, session, coach.id)

        self_headers = await hdrs(async_client, coach_user)
        detail = await async_client.get(me_period_api(PAST_START), headers=self_headers)
        assert detail.status_code == 200, detail.text
        row = next(s for s in detail.json()["data"]["sessions"] if s["date"] == session.date.isoformat())
        assert row["session_id"] == str(session.id)

        correction = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "durasi_salah", "text": "Durasinya salah", "session_id": str(session.id)},
            headers=self_headers,
        )
        assert correction.status_code == 200, correction.text
        data = correction.json()["data"]
        assert data["session_id"] == str(session.id)
        assert data["session_date"] == session.date.isoformat()
        assert data["session_program"] == program.name

        admin_headers = await hdrs(async_client, admin)
        admin_detail = await async_client.get(person_api(PAST_START, "coach", coach.id), headers=admin_headers)
        assert admin_detail.status_code == 200, admin_detail.text
        admin_corr = next(c for c in admin_detail.json()["data"]["corrections"] if c["id"] == data["id"])
        assert admin_corr["session_date"] == session.date.isoformat()
        assert admin_corr["session_program"] == program.name

    async def test_session_id_and_info_null_when_no_session_picked(
        self, seeded, test_db, create_test_user, async_client,
    ):
        coach_user, coach = await _make_coach(test_db, create_test_user, "sl2-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        self_headers = await hdrs(async_client, coach_user)
        res = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "lainnya", "text": "Tanpa sesi"},
            headers=self_headers,
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["session_id"] is None
        assert data["session_date"] is None
        assert data["session_program"] is None


# ═══════════════════════════════════════════════════════════════════════════
# Admin accept / reject
# ═══════════════════════════════════════════════════════════════════════════


class TestCorrectionResolve:
    async def test_accept_without_line(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="cr1-admin@example.com")
        role = await create_role("payroll-admin-cr1", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        coach_user, coach = await _make_coach(test_db, create_test_user, "cr1-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        self_headers = await hdrs(async_client, coach_user)
        create = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "lainnya", "text": "Tolong dicek"},
            headers=self_headers,
        )
        correction_id = create.json()["data"]["id"]

        admin_headers = await hdrs(async_client, admin)
        res = await async_client.post(
            f"{corrections_api(PAST_START, correction_id)}/accept",
            json={"note": "Sudah dicek, benar"},
            headers=admin_headers,
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["status"] == "diterima"
        assert data["manual_line_id"] is None

        notif = (
            await test_db.execute(select(Notification).where(Notification.user_id == coach_user.id))
        ).scalars().all()
        assert any("Koreksi honor diterima" in n.title for n in notif)

    async def test_accept_with_line_appears_in_slip(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="cr2-admin@example.com")
        role = await create_role("payroll-admin-cr2", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        coach_user, coach = await _make_coach(test_db, create_test_user, "cr2-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        self_headers = await hdrs(async_client, coach_user)
        create = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "tidak_tercatat", "text": "Sesi Sabtu belum masuk"},
            headers=self_headers,
        )
        correction_id = create.json()["data"]["id"]

        admin_headers = await hdrs(async_client, admin)
        res = await async_client.post(
            f"{corrections_api(PAST_START, correction_id)}/accept",
            json={
                "note": "Ditambahkan manual",
                "line": {"kind": "bonus", "qty": 150000, "note": "Sesi Sabtu tertinggal"},
            },
            headers=admin_headers,
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["manual_line_id"] is not None

        line = await test_db.get(PayrollManualLine, uuid.UUID(data["manual_line_id"]))
        assert line is not None
        assert line.amount == 150000

        detail = await async_client.get(person_api(PAST_START, "coach", coach.id), headers=admin_headers)
        assert detail.status_code == 200, detail.text
        assert any(ml["id"] == data["manual_line_id"] for ml in detail.json()["data"]["manual_lines"])
        correction_rows = detail.json()["data"]["corrections"]
        assert any(c["id"] == data["id"] and c["status"] == "diterima" for c in correction_rows)

    async def test_reject_requires_note(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="cr3-admin@example.com")
        role = await create_role("payroll-admin-cr3", permissions=["payroll.update"])
        await assign_role(admin, role)
        coach_user, coach = await _make_coach(test_db, create_test_user, "cr3-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        self_headers = await hdrs(async_client, coach_user)
        create = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "lainnya", "text": "Cek dong"},
            headers=self_headers,
        )
        correction_id = create.json()["data"]["id"]

        admin_headers = await hdrs(async_client, admin)
        empty = await async_client.post(
            f"{corrections_api(PAST_START, correction_id)}/reject", json={"note": ""}, headers=admin_headers,
        )
        assert empty.status_code == 422

        res = await async_client.post(
            f"{corrections_api(PAST_START, correction_id)}/reject",
            json={"note": "Sudah sesuai absensi, tidak ada yang salah"}, headers=admin_headers,
        )
        assert res.status_code == 200, res.text
        assert res.json()["data"]["status"] == "ditolak"

        notif = (
            await test_db.execute(select(Notification).where(Notification.user_id == coach_user.id))
        ).scalars().all()
        assert any("Koreksi honor ditolak" in n.title for n in notif)

    async def test_cannot_resolve_twice(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="cr4-admin@example.com")
        role = await create_role("payroll-admin-cr4", permissions=["payroll.update"])
        await assign_role(admin, role)
        coach_user, coach = await _make_coach(test_db, create_test_user, "cr4-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        self_headers = await hdrs(async_client, coach_user)
        create = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "lainnya", "text": "x"},
            headers=self_headers,
        )
        correction_id = create.json()["data"]["id"]
        admin_headers = await hdrs(async_client, admin)
        await async_client.post(
            f"{corrections_api(PAST_START, correction_id)}/reject",
            json={"note": "Ditolak"}, headers=admin_headers,
        )
        again = await async_client.post(
            f"{corrections_api(PAST_START, correction_id)}/reject",
            json={"note": "Ditolak lagi"}, headers=admin_headers,
        )
        assert again.status_code == 409

    async def test_resolve_requires_payroll_update(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        reader = await create_test_user(email="cr5-reader@example.com")
        role = await create_role("payroll-reader-cr5", permissions=["payroll.read"])
        await assign_role(reader, role)
        coach_user, coach = await _make_coach(test_db, create_test_user, "cr5-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=PAST_START)
        self_headers = await hdrs(async_client, coach_user)
        create = await async_client.post(
            f"{me_period_api(PAST_START)}/corrections",
            json={"kind": "lainnya", "text": "x"},
            headers=self_headers,
        )
        correction_id = create.json()["data"]["id"]
        reader_headers = await hdrs(async_client, reader)
        res = await async_client.post(
            f"{corrections_api(PAST_START, correction_id)}/accept", json={}, headers=reader_headers,
        )
        assert res.status_code == 403


# ═══════════════════════════════════════════════════════════════════════════
# Submit guard: blocked while any correction is menunggu
# ═══════════════════════════════════════════════════════════════════════════


class TestSubmitGuard:
    async def test_submit_blocked_while_pending_correction(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="sg1-admin@example.com")
        role = await create_role("payroll-admin-sg1", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        start = _bulanan_period(6, year=2024)
        coach_user, coach = await _make_coach(test_db, create_test_user, "sg1-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=start)
        self_headers = await hdrs(async_client, coach_user)
        await async_client.post(
            f"{me_period_api(start)}/corrections",
            json={"kind": "lainnya", "text": "Mohon dicek dulu"},
            headers=self_headers,
        )

        admin_headers = await hdrs(async_client, admin)
        pre = await async_client.get(periods_api(start), headers=admin_headers)
        assert pre.json()["data"]["can_submit"] is False
        assert "1 koreksi" in pre.json()["data"]["submit_reason"]
        person_row = next(p for p in pre.json()["data"]["people"] if p["id"] == str(coach.id))
        assert person_row["pending_corrections"] == 1

        submit = await async_client.post(f"{periods_api(start)}/submit", headers=admin_headers)
        assert submit.status_code == 409
        assert "koreksi" in submit.json()["error"]["message"]

    async def test_submit_allowed_after_correction_resolved(
        self, seeded, test_db, create_test_user, create_role, assign_role, async_client,
    ):
        admin = await create_test_user(email="sg2-admin@example.com")
        role = await create_role("payroll-admin-sg2", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        start = _bulanan_period(9, year=2025)
        coach_user, coach = await _make_coach(test_db, create_test_user, "sg2-coach@example.com")
        await _set_contract(test_db, "coach", coach.id, {"gp": 1_000_000}, effective_from=start)
        self_headers = await hdrs(async_client, coach_user)
        create = await async_client.post(
            f"{me_period_api(start)}/corrections",
            json={"kind": "lainnya", "text": "Mohon dicek"},
            headers=self_headers,
        )
        correction_id = create.json()["data"]["id"]

        admin_headers = await hdrs(async_client, admin)
        blocked = await async_client.post(f"{periods_api(start)}/submit", headers=admin_headers)
        assert blocked.status_code == 409

        await async_client.post(
            f"{corrections_api(start, correction_id)}/reject",
            json={"note": "Sudah sesuai"}, headers=admin_headers,
        )
        ok = await async_client.post(f"{periods_api(start)}/submit", headers=admin_headers)
        assert ok.status_code == 200, ok.text
        assert ok.json()["data"]["status"] == "diajukan"
