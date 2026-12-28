"""Honor Tahap 1 (kontrak honor-tahap1.md): payroll settings, components
catalogue, versioned contracts, bank masking, permissions.
"""
import uuid
from datetime import date, timedelta

import pytest_asyncio
from sqlalchemy import func, select

from app.api.v1.payroll import service as payroll_service
from app.core.payroll_seed import seed_payroll_components
from app.models.coach import CoachProfile
from app.models.payroll import PayrollContract
from app.models.staff import StaffMember

SETTINGS_API = "/api/v1/payroll/settings"
COMPONENTS_API = "/api/v1/payroll/components"
PASSWORD = "P@ssw0rd!123"  # conftest's create_test_user default


def contracts_api(person_type: str, person_id) -> str:
    return f"/api/v1/payroll/contracts/{person_type}/{person_id}"


async def hdrs(async_client, user, password: str = PASSWORD) -> dict:
    """Bearer + X-CSRF-Token headers (CSRFMiddleware guards every
    POST/PUT/PATCH/DELETE; GET-only callers may use the plain auth_headers
    fixture instead, since GET is CSRF-exempt).
    """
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


# ═══════════════════════════════════════════════════════════════════════════
# Period algorithm — all 3 cycles, cutoff/payday options, month/week boundaries
# ═══════════════════════════════════════════════════════════════════════════


class TestPeriodAlgorithm:
    def test_bulanan_tgl25_before_cutoff(self):
        start, end = payroll_service.period_for("bulanan", "tgl25", date(2000, 1, 1), date(2027, 3, 10))
        assert (start, end) == (date(2027, 2, 26), date(2027, 3, 25))

    def test_bulanan_tgl25_on_cutoff_day(self):
        # The cutoff day itself belongs to the period ending ON it.
        start, end = payroll_service.period_for("bulanan", "tgl25", date(2000, 1, 1), date(2027, 3, 25))
        assert (start, end) == (date(2027, 2, 26), date(2027, 3, 25))

    def test_bulanan_tgl25_day_after_cutoff(self):
        start, end = payroll_service.period_for("bulanan", "tgl25", date(2000, 1, 1), date(2027, 3, 26))
        assert (start, end) == (date(2027, 3, 26), date(2027, 4, 25))

    def test_bulanan_tgl20(self):
        start, end = payroll_service.period_for("bulanan", "tgl20", date(2000, 1, 1), date(2027, 3, 20))
        assert (start, end) == (date(2027, 2, 21), date(2027, 3, 20))

    def test_bulanan_akhir_handles_february_boundary(self):
        # Non-leap Feb 2027 has 28 days — "akhir" must resolve to the 28th,
        # not a hardcoded 30/31.
        start, end = payroll_service.period_for("bulanan", "akhir", date(2000, 1, 1), date(2027, 2, 28))
        assert end == date(2027, 2, 28)
        start2, end2 = payroll_service.period_for("bulanan", "akhir", date(2000, 1, 1), date(2027, 3, 1))
        assert start2 == date(2027, 3, 1) and end2 == date(2027, 3, 31)

    def test_bulanan_december_to_january_year_boundary(self):
        start, end = payroll_service.period_for("bulanan", "tgl25", date(2000, 1, 1), date(2027, 12, 26))
        assert (start, end) == (date(2027, 12, 26), date(2028, 1, 25))

    def test_mingguan_jumat_period_length_and_boundary(self):
        # effective_from itself a Friday (2027-01-01 is a Friday).
        eff = date(2027, 1, 1)
        assert eff.weekday() == 4
        start, end = payroll_service.period_for("mingguan", "jumat", eff, eff)
        assert (start, end) == (eff - timedelta(days=6), eff)
        start2, end2 = payroll_service.period_for("mingguan", "jumat", eff, eff + timedelta(days=1))
        assert start2 == eff + timedelta(days=1)
        assert end2 == eff + timedelta(days=7)
        assert (end2 - start2).days == 6

    def test_duamingguan_sabtu_length_14(self):
        eff = date(2027, 1, 2)  # a Saturday
        assert eff.weekday() == 5
        start, end = payroll_service.period_for("duamingguan", "sabtu", eff, eff)
        assert (end - start).days == 13
        assert end.weekday() == 5  # Saturday
        start2, end2 = payroll_service.period_for("duamingguan", "sabtu", eff, end + timedelta(days=1))
        assert start2 == end + timedelta(days=1)
        assert (end2 - start2).days == 13

    def test_mingguan_minggu_anchor_not_on_cutoff_weekday(self):
        # effective_from is a Wednesday; the first period still ends on the
        # next Sunday, not on effective_from itself.
        eff = date(2027, 1, 6)
        assert eff.weekday() == 2  # Wednesday
        start, end = payroll_service.period_for("mingguan", "minggu", eff, eff)
        assert end.weekday() == 6  # Sunday
        assert start <= eff <= end

    def test_next_period_start_is_always_day_after_end(self):
        _, end = payroll_service.period_for("bulanan", "tgl25", date(2000, 1, 1), date(2027, 3, 1))
        assert payroll_service.next_period_start(end) == date(2027, 3, 26)

    def test_payday_bulanan_tgl31_clamped_to_last_day(self):
        pay = payroll_service.payday_for("bulanan", "tgl31", date(2027, 2, 25))
        assert pay == date(2027, 2, 28)  # Feb has no 31st

    def test_payday_bulanan_tgl1_rolls_to_next_month(self):
        pay = payroll_service.payday_for("bulanan", "tgl1", date(2027, 3, 25))
        assert pay == date(2027, 4, 1)

    def test_payday_weekly_senin_after_period_end(self):
        end = date(2027, 1, 1)  # Friday
        pay = payroll_service.payday_for("mingguan", "senin", end)
        assert pay.weekday() == 0
        assert pay > end


# ═══════════════════════════════════════════════════════════════════════════
# Settings
# ═══════════════════════════════════════════════════════════════════════════


class TestSettings:
    async def test_default_settings_is_bulanan_tgl25_tgl31(self, async_client, create_test_user, auth_headers, create_role, assign_role):
        user = await create_test_user(email="s1@example.com")
        role = await create_role("payroll-reader", permissions=["payroll.read"])
        await assign_role(user, role)
        res = await async_client.get(SETTINGS_API, headers=auth_headers(user))
        assert res.status_code == 200
        data = res.json()["data"]
        assert data["current"]["cycle"] == "bulanan"
        assert data["current"]["cutoff"] == "tgl25"
        assert data["current"]["payday"] == "tgl31"

    async def test_put_settings_schedules_for_next_period_not_now(
        self, async_client, create_test_user, create_role, assign_role,
    ):
        user = await create_test_user(email="s2@example.com")
        role = await create_role("payroll-admin", permissions=["payroll.update", "payroll.read"])
        await assign_role(user, role)
        res = await async_client.put(
            SETTINGS_API, json={"cycle": "mingguan", "cutoff": "jumat", "payday": "senin"},
            headers=await hdrs(async_client, user),
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        # The current version is untouched; the change is scheduled.
        assert data["current"]["cycle"] == "bulanan"
        assert data["scheduled"] is not None
        assert data["scheduled"]["cycle"] == "mingguan"
        assert data["scheduled"]["effective_from"] == data["next_period_start"]

    async def test_put_settings_replaces_existing_schedule(
        self, async_client, create_test_user, create_role, assign_role,
    ):
        user = await create_test_user(email="s3@example.com")
        role = await create_role("payroll-admin2", permissions=["payroll.update", "payroll.read"])
        await assign_role(user, role)
        headers = await hdrs(async_client, user)
        await async_client.put(
            SETTINGS_API, json={"cycle": "mingguan", "cutoff": "jumat", "payday": "senin"}, headers=headers,
        )
        res = await async_client.put(
            SETTINGS_API, json={"cycle": "duamingguan", "cutoff": "sabtu", "payday": "selasa"}, headers=headers,
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["scheduled"]["cycle"] == "duamingguan"

    async def test_put_settings_no_perm_forbidden(self, async_client, create_test_user):
        user = await create_test_user(email="s4@example.com")
        res = await async_client.put(
            SETTINGS_API, json={"cycle": "bulanan", "cutoff": "tgl25", "payday": "tgl31"},
            headers=await hdrs(async_client, user),
        )
        assert res.status_code == 403

    async def test_invalid_cutoff_for_cycle_rejected(
        self, async_client, create_test_user, create_role, assign_role,
    ):
        user = await create_test_user(email="s5@example.com")
        role = await create_role("payroll-admin3", permissions=["payroll.update"])
        await assign_role(user, role)
        res = await async_client.put(
            SETTINGS_API, json={"cycle": "bulanan", "cutoff": "jumat", "payday": "tgl31"},
            headers=await hdrs(async_client, user),
        )
        assert res.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Components catalogue
# ═══════════════════════════════════════════════════════════════════════════


class TestComponents:
    async def test_lists_15_seeded_codes(self, async_client, seeded, create_test_user, auth_headers, create_role, assign_role):
        user = await create_test_user(email="c1@example.com")
        role = await create_role("payroll-reader2", permissions=["payroll.read"])
        await assign_role(user, role)
        res = await async_client.get(COMPONENTS_API, headers=auth_headers(user))
        assert res.status_code == 200
        rows = res.json()["data"]
        assert len(rows) == 15
        codes = {r["code"] for r in rows}
        assert codes == {
            "gp", "tj", "s2", "s3", "lb", "pv", "as", "tr", "ev", "lm",
            "emas", "perak", "perunggu", "pa", "ks",
        }
        gp = next(r for r in rows if r["code"] == "gp")
        assert gp["default_rate"] is None

    async def test_patch_default_rate(self, async_client, seeded, create_test_user, create_role, assign_role):
        user = await create_test_user(email="c2@example.com")
        role = await create_role("payroll-admin4", permissions=["payroll.update", "payroll.read"])
        await assign_role(user, role)
        res = await async_client.patch(
            f"{COMPONENTS_API}/s2", json={"default_rate": 50000}, headers=await hdrs(async_client, user),
        )
        assert res.status_code == 200, res.text
        assert res.json()["data"]["default_rate"] == 50000

    async def test_patch_gp_rejected_no_catalog_rate(
        self, async_client, seeded, create_test_user, create_role, assign_role,
    ):
        user = await create_test_user(email="c3@example.com")
        role = await create_role("payroll-admin5", permissions=["payroll.update"])
        await assign_role(user, role)
        res = await async_client.patch(
            f"{COMPONENTS_API}/gp", json={"default_rate": 1000}, headers=await hdrs(async_client, user),
        )
        assert res.status_code == 422

    async def test_patch_ks_rejected_no_catalog_rate(
        self, async_client, seeded, create_test_user, create_role, assign_role,
    ):
        user = await create_test_user(email="c4@example.com")
        role = await create_role("payroll-admin6", permissions=["payroll.update"])
        await assign_role(user, role)
        res = await async_client.patch(
            f"{COMPONENTS_API}/ks", json={"default_rate": 1000}, headers=await hdrs(async_client, user),
        )
        assert res.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Contracts: versioning, bank masking, permissions
# ═══════════════════════════════════════════════════════════════════════════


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


class TestContracts:
    async def test_first_contract_effective_current_period(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role, auth_headers,
    ):
        admin = await create_test_user(email="k1@example.com")
        role = await create_role("payroll-admin7", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "coach1@example.com")

        before = await async_client.get(contracts_api("coach", coach.id), headers=auth_headers(admin))
        assert before.json()["data"]["is_first"] is True

        res = await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 3_000_000}]},
            headers=await hdrs(async_client, admin),
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        settings = await payroll_service.get_settings(test_db)
        assert data["current"]["effective_from"] == settings.current_period.start.isoformat()
        assert data["current"]["scheme"] == "GAJI TETAP"
        # A further edit would now only take effect NEXT period (one
        # version already exists) — the FE note switches accordingly.
        assert data["is_first"] is False

    async def test_second_change_effective_next_period(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        admin = await create_test_user(email="k2@example.com")
        role = await create_role("payroll-admin8", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "coach2@example.com")
        headers = await hdrs(async_client, admin)

        await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1_000_000}]},
            headers=headers,
        )
        res = await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 2_000_000}]},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        settings = await payroll_service.get_settings(test_db)
        # The old version is still "current" (unchanged mid-period); the new
        # one is "scheduled" for the next period.
        assert data["current"]["components"][0]["amount"] == 1_000_000
        assert data["scheduled"]["components"][0]["amount"] == 2_000_000
        assert data["scheduled"]["effective_from"] == settings.next_period_start.isoformat()

    async def test_same_effective_from_replaces(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        admin = await create_test_user(email="k3@example.com")
        role = await create_role("payroll-admin9", permissions=["payroll.update", "payroll.read"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "coach3@example.com")
        headers = await hdrs(async_client, admin)

        # First save: effective THIS period (is_first).
        await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1_000_000}]},
            headers=headers,
        )
        # Second save: a contract now exists, so this schedules for NEXT period.
        await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1_200_000}]},
            headers=headers,
        )
        # Third save, before the second ever takes effect -> same
        # effective_from (next period start) -> replace, not stack.
        res = await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1_500_000}]},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["current"]["components"][0]["amount"] == 1_000_000
        assert data["scheduled"]["components"][0]["amount"] == 1_500_000
        count = (
            await test_db.execute(
                select(func.count()).select_from(PayrollContract).where(PayrollContract.coach_profile_id == coach.id)
            )
        ).scalar_one()
        assert count == 2  # the first (current) + the replaced scheduled one

    async def test_gp_required_positive(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        admin = await create_test_user(email="k4@example.com")
        role = await create_role("payroll-admin10", permissions=["payroll.update"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "coach4@example.com")
        res = await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 0}]},
            headers=await hdrs(async_client, admin),
        )
        assert res.status_code == 422

    async def test_tj_only_for_head_coach(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        admin = await create_test_user(email="k5@example.com")
        role = await create_role("payroll-admin11", permissions=["payroll.update"])
        await assign_role(admin, role)
        headers = await hdrs(async_client, admin)
        _, coach = await _make_coach(test_db, create_test_user, "coach5@example.com", position="coach")
        res = await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1}, {"code": "tj", "amount": 500000}]},
            headers=headers,
        )
        assert res.status_code == 422

        _, head = await _make_coach(test_db, create_test_user, "head5@example.com", position="head_coach")
        res2 = await async_client.put(
            contracts_api("coach", head.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1}, {"code": "tj", "amount": 500000}]},
            headers=headers,
        )
        assert res2.status_code == 200, res2.text

    async def test_coach_only_code_rejected_for_staff(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        admin = await create_test_user(email="k6@example.com")
        role = await create_role("payroll-admin12", permissions=["payroll.update"])
        await assign_role(admin, role)
        staff = await _make_staff(test_db)
        res = await async_client.put(
            contracts_api("staff", staff.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1}, {"code": "s2", "amount": None}]},
            headers=await hdrs(async_client, admin),
        )
        assert res.status_code == 422

    async def test_duplicate_component_rejected(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        admin = await create_test_user(email="k7@example.com")
        role = await create_role("payroll-admin13", permissions=["payroll.update"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "coach7@example.com")
        res = await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1}, {"code": "gp", "amount": 2}]},
            headers=await hdrs(async_client, admin),
        )
        assert res.status_code == 422

    async def test_bank_number_digits_length_validated(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        admin = await create_test_user(email="k8@example.com")
        role = await create_role("payroll-admin14", permissions=["payroll.update"])
        await assign_role(admin, role)
        _, coach = await _make_coach(test_db, create_test_user, "coach8@example.com")
        res = await async_client.put(
            contracts_api("coach", coach.id),
            json={
                "kind": "tetap", "bank_name": "BCA", "bank_account_number": "123",
                "bank_account_holder": "A", "components": [{"code": "gp", "amount": 1}],
            },
            headers=await hdrs(async_client, admin),
        )
        assert res.status_code == 422


# ═══════════════════════════════════════════════════════════════════════════
# Permission matrix: no perm / payroll.read / payroll.update / payroll.bank.read / self
# ═══════════════════════════════════════════════════════════════════════════


class TestPermissionMatrix:
    async def test_no_permission_forbidden(self, async_client, seeded, test_db, create_test_user, auth_headers):
        _, coach = await _make_coach(test_db, create_test_user, "pm1@example.com")
        other = await create_test_user(email="pm1-other@example.com")
        res = await async_client.get(contracts_api("coach", coach.id), headers=auth_headers(other))
        assert res.status_code == 403

    async def test_payroll_read_can_see_masked_bank(
        self, async_client, seeded, test_db, create_test_user, auth_headers, create_role, assign_role,
    ):
        admin = await create_test_user(email="pm2-admin@example.com")
        admin_role = await create_role("payroll-admin15", permissions=["payroll.update"])
        await assign_role(admin, admin_role)
        _, coach = await _make_coach(test_db, create_test_user, "pm2-coach@example.com")
        await async_client.put(
            contracts_api("coach", coach.id),
            json={
                "kind": "tetap", "bank_name": "BCA", "bank_account_number": "1234567890",
                "bank_account_holder": "Budi", "components": [{"code": "gp", "amount": 1}],
            },
            headers=await hdrs(async_client, admin),
        )

        reader = await create_test_user(email="pm2-reader@example.com")
        reader_role = await create_role("payroll-reader3", permissions=["payroll.read"])
        await assign_role(reader, reader_role)
        res = await async_client.get(contracts_api("coach", coach.id), headers=auth_headers(reader))
        assert res.status_code == 200
        assert res.json()["data"]["current"]["bank_account_number"] == "····7890"

    async def test_payroll_bank_read_sees_full_number(
        self, async_client, seeded, test_db, create_test_user, auth_headers, create_role, assign_role,
    ):
        admin = await create_test_user(email="pm3-admin@example.com")
        admin_role = await create_role("payroll-admin16", permissions=["payroll.update"])
        await assign_role(admin, admin_role)
        _, coach = await _make_coach(test_db, create_test_user, "pm3-coach@example.com")
        await async_client.put(
            contracts_api("coach", coach.id),
            json={
                "kind": "tetap", "bank_name": "BCA", "bank_account_number": "1234567890",
                "bank_account_holder": "Budi", "components": [{"code": "gp", "amount": 1}],
            },
            headers=await hdrs(async_client, admin),
        )

        bank_reader = await create_test_user(email="pm3-bankreader@example.com")
        bank_role = await create_role("payroll-bank-reader", permissions=["payroll.read", "payroll.bank.read"])
        await assign_role(bank_reader, bank_role)
        res = await async_client.get(contracts_api("coach", coach.id), headers=auth_headers(bank_reader))
        assert res.json()["data"]["current"]["bank_account_number"] == "1234567890"

    async def test_self_can_read_own_contract_full_bank_without_payroll_read(
        self, async_client, seeded, test_db, create_test_user, auth_headers, create_role, assign_role,
    ):
        admin = await create_test_user(email="pm4-admin@example.com")
        admin_role = await create_role("payroll-admin17", permissions=["payroll.update"])
        await assign_role(admin, admin_role)
        owner, coach = await _make_coach(test_db, create_test_user, "pm4-coach@example.com")
        await async_client.put(
            contracts_api("coach", coach.id),
            json={
                "kind": "tetap", "bank_name": "BCA", "bank_account_number": "1234567890",
                "bank_account_holder": "Budi", "components": [{"code": "gp", "amount": 1}],
            },
            headers=await hdrs(async_client, admin),
        )
        res = await async_client.get(contracts_api("coach", coach.id), headers=auth_headers(owner))
        assert res.status_code == 200
        assert res.json()["data"]["current"]["bank_account_number"] == "1234567890"

    async def test_other_coach_cannot_read_someone_elses_contract(
        self, async_client, seeded, test_db, create_test_user, auth_headers,
    ):
        _, coach = await _make_coach(test_db, create_test_user, "pm5-coach@example.com")
        other_owner, _other_coach = await _make_coach(test_db, create_test_user, "pm5-other@example.com")
        res = await async_client.get(contracts_api("coach", coach.id), headers=auth_headers(other_owner))
        assert res.status_code == 403

    async def test_payroll_read_alone_cannot_write(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        reader = await create_test_user(email="pm6-reader@example.com")
        role = await create_role("payroll-reader4", permissions=["payroll.read"])
        await assign_role(reader, role)
        _, coach = await _make_coach(test_db, create_test_user, "pm6-coach@example.com")
        res = await async_client.put(
            contracts_api("coach", coach.id),
            json={"kind": "tetap", "components": [{"code": "gp", "amount": 1}]},
            headers=await hdrs(async_client, reader),
        )
        assert res.status_code == 403


# ═══════════════════════════════════════════════════════════════════════════
# Review fix: PUT is full-replace, but an omitted bank_account_number must
# not wipe out the stored number for an editor who cannot see it (editor
# has payroll.update without payroll.bank.read, so FE omits the field).
# ═══════════════════════════════════════════════════════════════════════════


class TestBankNumberOmittedField:
    async def _seed_contract_with_bank(self, async_client, test_db, create_test_user, create_role, assign_role, email):
        admin = await create_test_user(email=f"{email}-admin@example.com")
        admin_role = await create_role(f"payroll-admin-{email}", permissions=["payroll.update", "payroll.bank.read"])
        await assign_role(admin, admin_role)
        _, coach = await _make_coach(test_db, create_test_user, f"{email}-coach@example.com")
        await async_client.put(
            contracts_api("coach", coach.id),
            json={
                "kind": "tetap", "bank_name": "BCA", "bank_account_number": "1234567890",
                "bank_account_holder": "Budi", "components": [{"code": "gp", "amount": 1_000_000}],
            },
            headers=await hdrs(async_client, admin),
        )
        return coach

    async def test_omitted_field_keeps_existing_bank_number(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        coach = await self._seed_contract_with_bank(
            async_client, test_db, create_test_user, create_role, assign_role, "bn1",
        )
        editor = await create_test_user(email="bn1-editor@example.com")
        editor_role = await create_role("payroll-editor-no-bank1", permissions=["payroll.update"])
        await assign_role(editor, editor_role)
        headers = await hdrs(async_client, editor)

        # The editor cannot see the bank number, so the FE omits the key
        # entirely (no `bank_account_number` in the body at all).
        payload = {
            "kind": "tetap", "bank_name": "BCA", "bank_account_holder": "Budi",
            "components": [{"code": "gp", "amount": 1_200_000}],
        }
        assert "bank_account_number" not in payload
        res = await async_client.put(contracts_api("coach", coach.id), json=payload, headers=headers)
        assert res.status_code == 200, res.text
        # The PUT response itself must not reveal the full number to an
        # editor without payroll.bank.read.
        assert "1234567890" not in res.text
        assert res.json()["data"]["scheduled"]["bank_account_number"].endswith("7890")

        bank_reader = await create_test_user(email="bn1-bankreader@example.com")
        bank_role = await create_role("payroll-bank-reader-bn1", permissions=["payroll.read", "payroll.bank.read"])
        await assign_role(bank_reader, bank_role)
        check = await async_client.get(contracts_api("coach", coach.id), headers=await hdrs(async_client, bank_reader))
        # Second save schedules for next period -> check the "scheduled" version.
        assert check.json()["data"]["scheduled"]["bank_account_number"] == "1234567890"

    async def test_explicit_null_still_clears_bank_number(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        coach = await self._seed_contract_with_bank(
            async_client, test_db, create_test_user, create_role, assign_role, "bn2",
        )
        bank_editor = await create_test_user(email="bn2-editor@example.com")
        editor_role = await create_role("payroll-editor-bank2", permissions=["payroll.update", "payroll.bank.read"])
        await assign_role(bank_editor, editor_role)
        headers = await hdrs(async_client, bank_editor)

        payload = {
            "kind": "tetap", "bank_name": "BCA", "bank_account_holder": "Budi",
            "bank_account_number": None,
            "components": [{"code": "gp", "amount": 1_200_000}],
        }
        res = await async_client.put(contracts_api("coach", coach.id), json=payload, headers=headers)
        assert res.status_code == 200, res.text
        assert res.json()["data"]["scheduled"]["bank_account_number"] is None

    async def test_explicit_value_replaces_bank_number(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role,
    ):
        coach = await self._seed_contract_with_bank(
            async_client, test_db, create_test_user, create_role, assign_role, "bn3",
        )
        bank_editor = await create_test_user(email="bn3-editor@example.com")
        editor_role = await create_role("payroll-editor-bank3", permissions=["payroll.update", "payroll.bank.read"])
        await assign_role(bank_editor, editor_role)
        headers = await hdrs(async_client, bank_editor)

        payload = {
            "kind": "tetap", "bank_name": "BCA", "bank_account_holder": "Budi",
            "bank_account_number": "9999988888",
            "components": [{"code": "gp", "amount": 1_200_000}],
        }
        res = await async_client.put(contracts_api("coach", coach.id), json=payload, headers=headers)
        assert res.status_code == 200, res.text
        assert res.json()["data"]["scheduled"]["bank_account_number"] == "9999988888"

    async def test_omitted_field_masking_unchanged_on_a_later_read(
        self, async_client, seeded, test_db, create_test_user, create_role, assign_role, auth_headers,
    ):
        coach = await self._seed_contract_with_bank(
            async_client, test_db, create_test_user, create_role, assign_role, "bn4",
        )
        editor = await create_test_user(email="bn4-editor@example.com")
        editor_role = await create_role("payroll-editor-no-bank4", permissions=["payroll.update"])
        await assign_role(editor, editor_role)
        headers = await hdrs(async_client, editor)

        payload = {
            "kind": "tetap", "bank_name": "BCA", "bank_account_holder": "Budi",
            "components": [{"code": "gp", "amount": 1_200_000}],
        }
        res = await async_client.put(contracts_api("coach", coach.id), json=payload, headers=headers)
        assert res.status_code == 200, res.text
        # Editor lacks payroll.bank.read: the PUT response is masked too.
        assert res.json()["data"]["scheduled"]["bank_account_number"] == "····7890"

        # Masking (contract §Permissions) is unaffected by this fix: a plain
        # payroll.read viewer still only sees the masked number on a GET.
        reader = await create_test_user(email="bn4-reader@example.com")
        reader_role = await create_role("payroll-reader-bn4", permissions=["payroll.read"])
        await assign_role(reader, reader_role)
        check = await async_client.get(contracts_api("coach", coach.id), headers=auth_headers(reader))
        assert check.json()["data"]["scheduled"]["bank_account_number"] == "····7890"
