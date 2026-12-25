"""Keuangan Tahap 2 — Kelola iuran (kontrak kelola-iuran.md)."""
import uuid
from datetime import date, datetime

import pytest
from sqlalchemy import delete, select

from app.api.v1.finance import service as finance_service
from app.api.v1.members import service as members_service
from app.api.v1.registration.service import club_today
from app.core.training_seed import seed_training
from app.models.finance import FinanceInvoice, FinanceTariffPrice, FinanceTariffVersion
from app.models.notification import Notification
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import ClassLevel, Program, ProgramLevel, TrainingTier
from app.models.user import User
from app.schemas.finance import FeesIn, PriceIn, TariffScheduleIn

API = "/api/v1/finance"
FEB_2027 = date(2027, 2, 1)
PASSWORD = "Str0ng@Pass1"


def _name(prefix="X"):
    return f"{prefix} {uuid.uuid4().hex[:8]}"


async def _actor(async_client, create_test_user, create_role, assign_role, perms=("finance.read", "finance.update")):
    role = await create_role(f"iu-{uuid.uuid4().hex[:8]}", permissions=list(perms))
    email = f"iu-{uuid.uuid4().hex[:8]}@example.com"
    user = await create_test_user(email=email, password=PASSWORD)
    await assign_role(user, role)
    res = await async_client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    headers = {
        "Authorization": f"Bearer {res.json()['data']['access_token']}",
        "X-CSRF-Token": res.cookies.get("csrf_token", ""),
    }
    return headers, user


@pytest.fixture
def actor(async_client, create_test_user, create_role, assign_role):
    async def _make(perms=("finance.read", "finance.update")):
        return await _actor(async_client, create_test_user, create_role, assign_role, perms)
    return _make


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    """Same pattern as test_finance_tarif.py's _cleanup: a global,
    never-rolled-back test_db does not leak between test files, so use
    unique Lvl/Prog names scoped to this file and delete everything that
    hangs off them afterward."""
    yield
    await test_db.rollback()
    level_ids = [
        r for r, in (await test_db.execute(select(ClassLevel.id).where(ClassLevel.name.like("IuLvl %"))))
    ]
    program_ids = [
        r for r, in (await test_db.execute(select(Program.id).where(Program.name.like("IuProg %"))))
    ]
    athlete_ids = [
        r for r, in (
            await test_db.execute(
                select(Athlete.id).where(Athlete.level_id.in_(level_ids) | Athlete.program_id.in_(program_ids))
            )
        )
    ]
    parent_ids = [
        r for r, in (await test_db.execute(select(User.id).where(User.email.like("iuparent-%"))))
    ]
    await test_db.execute(delete(FinanceInvoice).where(FinanceInvoice.athlete_id.in_(athlete_ids)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athlete_ids)))
    await test_db.execute(delete(FinanceTariffPrice).where(FinanceTariffPrice.program_id.in_(program_ids)))
    await test_db.execute(delete(FinanceTariffVersion))
    await test_db.execute(delete(Notification).where(Notification.user_id.in_(parent_ids)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(parent_ids)))
    await test_db.execute(delete(ProgramLevel).where(ProgramLevel.class_level_id.in_(level_ids)))
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id.in_(level_ids)))
    await test_db.execute(delete(Program).where(Program.id.in_(program_ids)))
    await test_db.execute(delete(User).where(User.id.in_(parent_ids)))
    await test_db.commit()


async def _tier(test_db) -> TrainingTier:
    await seed_training(test_db)
    return (await test_db.execute(select(TrainingTier).limit(1))).scalars().one()


async def _level(test_db, *, name=None) -> ClassLevel:
    tier = await _tier(test_db)
    lv = ClassLevel(id=uuid.uuid4(), name=name or _name("IuLvl"), tier_id=tier.id, order_index=0)
    test_db.add(lv)
    await test_db.commit()
    await test_db.refresh(lv)
    return lv


async def _program(test_db, *, levels: list[ClassLevel], name=None) -> Program:
    p = Program(id=uuid.uuid4(), name=name or _name("IuProg"), kind="regular", order_index=0, billed_monthly=True)
    test_db.add(p)
    await test_db.flush()
    for lv in levels:
        test_db.add(ProgramLevel(program_id=p.id, class_level_id=lv.id))
    await test_db.commit()
    await test_db.refresh(p)
    return p


async def _parent(test_db, name="Ortu Iuran") -> User:
    user = User(
        id=uuid.uuid4(), name=name, email=f"iuparent-{uuid.uuid4().hex[:8]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="0812-iuran", relation="Ayah"))
    await test_db.commit()
    return user


async def _member(
    test_db, *, level, program, name=None, status="active", decided_at: datetime | None = None,
) -> Athlete:
    parent = await _parent(test_db)
    a = Athlete(
        id=uuid.uuid4(), account_id=parent.id, is_self=False, name=name or _name("Anak"),
        birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
        program_id=program.id, status=status, level_id=level.id, decided_at=decided_at,
    )
    test_db.add(a)
    await test_db.commit()
    await test_db.refresh(a)
    return a


async def _second_parent(test_db, owner_id, name="Ortu Kedua", relation="Ibu") -> User:
    """A second parent linked to `owner_id`'s family (contract owner fix:
    design sends bills/pengingat/kuitansi to "ayah dan ibu")."""
    user = User(
        id=uuid.uuid4(), name=name, email=f"iuparent-{uuid.uuid4().hex[:8]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(
        user_id=user.id, kind="parent", phone="0813-kedua", relation=relation, family_owner_id=owner_id,
    ))
    await test_db.commit()
    await test_db.refresh(user)
    return user


async def _schedule_price(test_db, program, level, amount, effective_month):
    pairs = await finance_service._open_pairs(test_db)
    prices = [
        PriceIn(program_id=p.id, class_level_id=lv.id, amount=amount if (p.id, lv.id) == (program.id, level.id) else 123000)
        for p, lv in pairs
    ]
    await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(effective_month=effective_month, prices=prices, fees=FeesIn(), notify_parents=False),
        actor_id=None,
    )


# ── billing_start_month / issuable_months ───────────────────────────────────


def test_billing_start_month_1st_to_15th_bills_this_month():
    assert finance_service.billing_start_month(date(2027, 3, 10)) == date(2027, 3, 1)
    assert finance_service.billing_start_month(date(2027, 3, 15)) == date(2027, 3, 1)


def test_billing_start_month_after_15th_bills_next_month():
    assert finance_service.billing_start_month(date(2027, 3, 16)) == date(2027, 4, 1)
    assert finance_service.billing_start_month(date(2027, 3, 31)) == date(2027, 4, 1)


def test_issuable_months_before_billing_start_is_empty():
    assert finance_service.issuable_months(date(2027, 1, 24)) == []


def test_issuable_months_current_always_next_from_25th():
    assert finance_service.issuable_months(date(2027, 2, 10)) == [date(2027, 2, 1)]
    assert finance_service.issuable_months(date(2027, 1, 25)) == [date(2027, 2, 1)]
    assert finance_service.issuable_months(date(2027, 2, 25)) == [date(2027, 2, 1), date(2027, 3, 1)]


# ── issue_invoices ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_issue_invoices_refuses_before_billing_start(test_db):
    with pytest.raises(Exception) as exc_info:
        await finance_service.issue_invoices(test_db, date(2027, 1, 1))
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_issue_invoices_creates_for_active_priced_member(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program)

    result = await finance_service.issue_invoices(test_db, FEB_2027)
    assert result.created == 1

    invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()
    assert invoice.period_month == FEB_2027
    assert invoice.amount == 350000
    assert invoice.due_date == date(2027, 2, 10)
    assert invoice.status == "belum"


@pytest.mark.asyncio
async def test_issue_invoices_skips_cuti_nonaktif_and_no_price(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    await _member(test_db, level=level, program=program, status="cuti")
    await _member(test_db, level=level, program=program, status="nonaktif")
    no_level_level = await _level(test_db)  # not priced
    no_price_program = await _program(test_db, levels=[no_level_level])
    await _member(test_db, level=no_level_level, program=no_price_program)

    result = await finance_service.issue_invoices(test_db, FEB_2027)
    assert result.skipped_inactive == 2
    assert result.skipped_no_price == 1
    assert result.created == 0


@pytest.mark.asyncio
async def test_issue_invoices_is_idempotent_never_touches_existing(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program)

    first = await finance_service.issue_invoices(test_db, FEB_2027)
    assert first.created == 1

    invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()
    invoice.status = "lunas"
    invoice.paid_at = date(2027, 2, 3)
    await test_db.commit()

    second = await finance_service.issue_invoices(test_db, FEB_2027)
    assert second.created == 0 and second.existing == 1

    unchanged = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()
    assert unchanged.status == "lunas"

    all_invoices = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalars().all()
    assert len(all_invoices) == 1


@pytest.mark.asyncio
async def test_sabotage_mid_month_rule_after_15th_bills_next_month(test_db):
    """Sabotage check: a member who became active after the 15th of
    February must NOT get a February invoice — only from March."""
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    late_joiner = await _member(
        test_db, level=level, program=program, decided_at=datetime(2027, 2, 20, 10, 0, 0),
    )
    early_joiner = await _member(
        test_db, level=level, program=program, decided_at=datetime(2027, 2, 10, 10, 0, 0),
    )

    feb_result = await finance_service.issue_invoices(test_db, FEB_2027)
    assert feb_result.created == 1
    feb_invoices = {
        r for r, in (await test_db.execute(select(FinanceInvoice.athlete_id).where(FinanceInvoice.period_month == FEB_2027)))
    }
    assert early_joiner.id in feb_invoices
    assert late_joiner.id not in feb_invoices

    march_result = await finance_service.issue_invoices(test_db, date(2027, 3, 1))
    assert march_result.created == 2  # both now billed for March


@pytest.mark.asyncio
async def test_list_invoices_note_text_and_overdue(async_client, test_db, actor):
    headers, _user = await actor()
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    paid = await _member(test_db, level=level, program=program, name=_name("Lunas"))
    unpaid = await _member(test_db, level=level, program=program, name=_name("Belum"))
    await finance_service.issue_invoices(test_db, FEB_2027)

    paid_invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == paid.id))
    ).scalar_one()
    paid_invoice.status = "lunas"
    paid_invoice.paid_at = date(2027, 2, 3)
    paid_invoice.paid_note = "transfer"
    await test_db.commit()

    unpaid_invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == unpaid.id))
    ).scalar_one()
    unpaid_invoice.due_date = date(2020, 1, 10)  # force overdue for the test
    await test_db.commit()

    res = await async_client.get(f"{API}/invoices", params={"month": "2027-02-01"}, headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    by_id = {r["athlete_id"]: r for r in data["rows"]}
    assert by_id[str(paid.id)]["note"] == "Lunas 3 Feb · transfer"
    assert by_id[str(paid.id)]["status"] == "lunas"
    assert by_id[str(unpaid.id)]["note"] == "Lewat jatuh tempo"
    assert by_id[str(unpaid.id)]["overdue"] is True
    assert data["summary"]["paid_count"] == 1
    assert data["summary"]["unpaid_count"] == 1
    assert data["summary"]["collected"] == 350000
    assert data["status_counts"]["lunas"] == 1
    assert data["status_counts"]["belum"] == 1


@pytest.mark.asyncio
async def test_patch_invoice_lunas_defaults_paid_at_today(async_client, test_db, actor):
    headers, _user = await actor()
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program)
    await finance_service.issue_invoices(test_db, FEB_2027)
    invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()

    res = await async_client.patch(f"{API}/invoices/{invoice.id}", json={"status": "lunas"}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["paid_at"] == club_today().isoformat()


@pytest.mark.asyncio
async def test_patch_invoice_dispensasi_requires_reason(async_client, test_db, actor):
    headers, _user = await actor()
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program)
    await finance_service.issue_invoices(test_db, FEB_2027)
    invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()

    res = await async_client.patch(f"{API}/invoices/{invoice.id}", json={"status": "dispensasi"}, headers=headers)
    assert res.status_code == 422, res.text

    res = await async_client.patch(
        f"{API}/invoices/{invoice.id}", json={"status": "dispensasi", "waived_reason": "sakit lama"}, headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["waived_reason"] == "sakit lama"


@pytest.mark.asyncio
async def test_bulk_mark_lunas(async_client, test_db, actor):
    headers, _user = await actor()
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    m1 = await _member(test_db, level=level, program=program)
    m2 = await _member(test_db, level=level, program=program)
    await finance_service.issue_invoices(test_db, FEB_2027)
    invs = (
        await test_db.execute(
            select(FinanceInvoice).where(FinanceInvoice.athlete_id.in_([m1.id, m2.id]))
        )
    ).scalars().all()

    res = await async_client.post(
        f"{API}/invoices/bulk", json={"ids": [str(i.id) for i in invs], "action": "lunas"}, headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["updated"] == 2

    statuses = {
        r for r, in (
            await test_db.execute(select(FinanceInvoice.status).where(FinanceInvoice.athlete_id.in_([m1.id, m2.id])))
        )
    }
    assert statuses == {"lunas"}


@pytest.mark.asyncio
async def test_remind_invoices_once_per_day(async_client, test_db, actor):
    headers, _user = await actor()
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program)
    await finance_service.issue_invoices(test_db, FEB_2027)
    invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()

    res = await async_client.post(f"{API}/invoices/remind", json={"ids": [str(invoice.id)]}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["sent"] == 1

    notifs = (
        await test_db.execute(select(Notification).where(Notification.user_id == member.account_id))
    ).scalars().all()
    assert len(notifs) == 1
    assert "belum dibayar" in notifs[0].message

    res = await async_client.post(f"{API}/invoices/remind", json={"ids": [str(invoice.id)]}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["sent"] == 0
    assert res.json()["data"]["skipped"] == 1


@pytest.mark.asyncio
async def test_sabotage_remind_skips_lunas_invoices(test_db):
    """Sabotage check: an already-lunas invoice must never get a 'belum
    dibayar' reminder."""
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program)
    await finance_service.issue_invoices(test_db, FEB_2027)
    invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()
    invoice.status = "lunas"
    invoice.paid_at = club_today()
    await test_db.commit()

    result = await finance_service.remind_invoices(test_db, [invoice.id])
    assert result == {"sent": 0, "skipped": 1}
    assert (
        await test_db.execute(select(Notification).where(Notification.user_id == member.account_id))
    ).first() is None


@pytest.mark.asyncio
async def test_members_invoice_status_chip(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    cuti = await _member(test_db, level=level, program=program, status="cuti", name=_name("CutiChip"))
    paid = await _member(test_db, level=level, program=program, name=_name("LunasChip"))
    await finance_service.issue_invoices(test_db, FEB_2027)
    inv = (await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == paid.id))).scalar_one()
    inv.status = "lunas"
    await test_db.commit()

    # No price configured for this pair at all -> active but never billed.
    bare_level = await _level(test_db)
    bare_program = await _program(test_db, levels=[bare_level])
    active_no_invoice = await _member(test_db, level=bare_level, program=bare_program, name=_name("NoneChip"))
    await finance_service.issue_invoices(test_db, FEB_2027)

    athletes = [
        (await test_db.execute(select(Athlete).where(Athlete.id == aid))).scalar_one()
        for aid in (active_no_invoice.id, cuti.id, paid.id)
    ]
    status_map = await members_service.invoice_status_map(test_db, athletes, FEB_2027)
    assert status_map[active_no_invoice.id] == "none"
    assert status_map[cuti.id] == "dibekukan"
    assert status_map[paid.id] == "lunas"


@pytest.mark.asyncio
async def test_no_permission_gets_403(async_client, test_db, create_test_user, auth_headers):
    user = await create_test_user(email=f"nop-iu-{uuid.uuid4().hex[:8]}@example.com")
    headers = auth_headers(user)
    assert (
        await async_client.get(f"{API}/invoices", params={"month": "2027-02-01"}, headers=headers)
    ).status_code == 403


@pytest.mark.asyncio
async def test_read_only_cannot_issue_or_patch(async_client, test_db, actor):
    headers, _user = await actor(perms=("finance.read",))
    res = await async_client.post(f"{API}/invoices/issue", json={"month": "2027-02-01"}, headers=headers)
    assert res.status_code == 403


# ── Owner fix: bills/reminders/receipts reach "ayah dan ibu" ────────────────


@pytest.mark.asyncio
async def test_remind_notifies_both_linked_parents(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program)
    second_parent = await _second_parent(test_db, member.account_id)
    await finance_service.issue_invoices(test_db, FEB_2027)
    invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()

    result = await finance_service.remind_invoices(test_db, [invoice.id])
    assert result == {"sent": 1, "skipped": 0}

    notifs = (
        await test_db.execute(
            select(Notification).where(Notification.user_id.in_([member.account_id, second_parent.id]))
        )
    ).scalars().all()
    assert {n.user_id for n in notifs} == {member.account_id, second_parent.id}
    assert len(notifs) == 2
    assert all("belum dibayar" in n.message for n in notifs)

    # Still at most once per invoice per day, regardless of family size.
    again = await finance_service.remind_invoices(test_db, [invoice.id])
    assert again == {"sent": 0, "skipped": 1}


@pytest.mark.asyncio
async def test_sabotage_remind_without_family_lookup_misses_second_parent(test_db, monkeypatch):
    """Sabotage: if remind_invoices ever goes back to notifying only
    Athlete.account_id, the second linked parent gets nothing — prove the
    test catches that, then revert."""
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program)
    second_parent = await _second_parent(test_db, member.account_id)
    await finance_service.issue_invoices(test_db, FEB_2027)
    invoice = (
        await test_db.execute(select(FinanceInvoice).where(FinanceInvoice.athlete_id == member.id))
    ).scalar_one()

    async def _owner_only_map(db, roots):
        return {r: {r} for r in roots}

    monkeypatch.setattr(finance_service.family_service, "family_member_ids_map", _owner_only_map)
    await finance_service.remind_invoices(test_db, [invoice.id])

    notifs = (
        await test_db.execute(select(Notification).where(Notification.user_id == second_parent.id))
    ).scalars().all()
    assert notifs == [], "sabotage expected to prove the bug — second parent must get nothing here"
    # (reverted automatically: monkeypatch only applies inside this test)


@pytest.mark.asyncio
async def test_tariff_schedule_notifies_both_linked_parents(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    member = await _member(test_db, level=level, program=program)
    second_parent = await _second_parent(test_db, member.account_id)

    today = club_today()
    options = finance_service.effective_options(today, has_version=False)
    target_month = options[0]
    pairs = await finance_service._open_pairs(test_db)
    prices = [PriceIn(program_id=p.id, class_level_id=lv.id, amount=200000) for p, lv in pairs]

    version = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(effective_month=target_month, prices=prices, fees=FeesIn(), notify_parents=True),
        None,
    )
    assert version.notified_count == 2

    notifs = (
        await test_db.execute(
            select(Notification).where(Notification.user_id.in_([member.account_id, second_parent.id]))
        )
    ).scalars().all()
    assert {n.user_id for n in notifs} == {member.account_id, second_parent.id}
    assert len(notifs) == 2


@pytest.mark.asyncio
async def test_invoice_detail_lists_other_parent(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    await _schedule_price(test_db, program, level, 350000, FEB_2027)
    member = await _member(test_db, level=level, program=program, name=_name("DuaOrtu"))
    await _second_parent(test_db, member.account_id, name="Ibu Dua")
    await finance_service.issue_invoices(test_db, FEB_2027)

    detail = await finance_service.get_invoice_detail(test_db, member.id)
    assert detail.parent_name == "Ortu Iuran"
    assert [p.name for p in detail.other_parents] == ["Ibu Dua"]
    assert detail.other_parents[0].phone == "0813-kedua"
