"""Keuangan Tahap 1 — Tarif (kontrak tarif.md)."""
import uuid
from datetime import date

import pytest
from sqlalchemy import delete, select

from app.api.v1.finance import service as finance_service
from app.api.v1.registration.service import club_today
from app.core.training_seed import seed_training
from app.models.finance import FinanceTariffPrice, FinanceTariffVersion
from app.models.notification import Notification
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import ClassLevel, Program, ProgramLevel, TrainingTier
from app.models.user import User
from app.schemas.finance import FeesIn, PriceIn, TariffScheduleIn

API = "/api/v1/finance"
PASSWORD = "Str0ng@Pass1"


def _name(prefix="X"):
    return f"{prefix} {uuid.uuid4().hex[:8]}"


async def _actor(async_client, test_db, create_test_user, create_role, assign_role, perms=("finance.read", "finance.update")):
    role = await create_role(f"fin-{uuid.uuid4().hex[:8]}", permissions=list(perms))
    email = f"fin-{uuid.uuid4().hex[:8]}@example.com"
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
def actor(async_client, test_db, create_test_user, create_role, assign_role):
    async def _make(perms=("finance.read", "finance.update")):
        return await _actor(async_client, test_db, create_test_user, create_role, assign_role, perms)
    return _make


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    """Same pattern as tests/test_members.py: unique Lvl/Prog names here, so
    a global, never-rolled-back test_db does not leak between test files."""
    yield
    await test_db.rollback()
    level_ids = [
        r for r, in (await test_db.execute(select(ClassLevel.id).where(ClassLevel.name.like("FinLvl %"))))
    ]
    program_ids = [
        r for r, in (await test_db.execute(select(Program.id).where(Program.name.like("FinProg %"))))
    ]
    athlete_ids = [
        r for r, in (
            await test_db.execute(
                select(Athlete.id).where(Athlete.level_id.in_(level_ids) | Athlete.program_id.in_(program_ids))
            )
        )
    ]
    parent_ids = [
        r for r, in (await test_db.execute(select(User.id).where(User.email.like("finparent-%"))))
    ]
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
    lv = ClassLevel(id=uuid.uuid4(), name=name or _name("FinLvl"), tier_id=tier.id, order_index=0)
    test_db.add(lv)
    await test_db.commit()
    await test_db.refresh(lv)
    return lv


async def _program(test_db, *, levels: list[ClassLevel], name=None, kind="regular", billed_monthly=None) -> Program:
    p = Program(id=uuid.uuid4(), name=name or _name("FinProg"), kind=kind, order_index=0)
    # Mirror training/service.py's create_program default (not exercised
    # here since this helper writes the ORM row directly, bypassing the
    # service layer): regular/private billed by default, else not.
    p.billed_monthly = billed_monthly if billed_monthly is not None else kind in ("regular", "private")
    test_db.add(p)
    await test_db.flush()
    for lv in levels:
        test_db.add(ProgramLevel(program_id=p.id, class_level_id=lv.id))
    await test_db.commit()
    await test_db.refresh(p)
    return p


async def _parent(test_db, name="Ortu Tarif") -> User:
    user = User(
        id=uuid.uuid4(), name=name, email=f"finparent-{uuid.uuid4().hex[:8]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="0812", relation="Ayah"))
    await test_db.commit()
    return user


async def _member(test_db, *, level, program, name=None) -> Athlete:
    parent = await _parent(test_db)
    a = Athlete(
        id=uuid.uuid4(), account_id=parent.id, is_self=False, name=name or _name("Anak"),
        birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
        program_id=program.id, status="active", level_id=level.id, decided_at=None,
    )
    test_db.add(a)
    await test_db.commit()
    await test_db.refresh(a)
    return a


async def _full_prices(test_db, overrides: dict[tuple[uuid.UUID, uuid.UUID], int], default: int = 123000) -> list[PriceIn]:
    """Every pair the whole app currently has open (contract: seed_training
    runs once and its programs/levels stay open across the whole test
    session), with `default` for anything not in `overrides` — schedule_
    tariff requires a price for EVERY open pair, not just the ones a single
    test cares about."""
    pairs = await finance_service._open_pairs(test_db)
    out = []
    for p, lv in pairs:
        amount = overrides.get((p.id, lv.id), default)
        out.append(PriceIn(program_id=p.id, class_level_id=lv.id, amount=amount))
    return out


def _first_option(test_db_options: list[date]) -> date:
    return test_db_options[0]


def _first_scheduled_option(options: list[date], today: date) -> date:
    """The first offered month that actually lands as TERJADWAL (strictly
    after the current WIB month) — `options[0]` can be the current month
    itself under the first-setup exception, which goes live immediately
    (BERLAKU) instead of being scheduled."""
    today_month = finance_service.month_start(today)
    return next(o for o in options if o > today_month)


# ── effective_options ────────────────────────────────────────────────────────


def test_effective_options_normal_rule_is_3_months_at_least_30_days_out():
    today = date(2026, 12, 25)
    options = finance_service.effective_options(today, has_version=True)
    assert options == [date(2027, 2, 1), date(2027, 3, 1), date(2027, 4, 1)]


def test_effective_options_first_setup_adds_current_and_next_month():
    today = date(2026, 12, 25)
    options = finance_service.effective_options(today, has_version=False)
    # Normal 3 (Feb/Mar/Apr 2027) plus the first-setup exception (Dec 2026, Jan 2027).
    assert options == [
        date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1), date(2027, 3, 1), date(2027, 4, 1),
    ]


def test_sabotage_effective_options_boundary_is_inclusive_30_days():
    """Sabotage check: a month start exactly 30 days out must be included
    (>=), not excluded by an off-by-one (>)."""
    today = date(2026, 12, 2)  # today + 30 days == 2027-01-01 exactly
    options = finance_service.effective_options(today, has_version=True)
    assert options[0] == date(2027, 1, 1)


# ── open pairs / price_for ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_price_for_returns_none_before_any_version(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    assert await finance_service.price_for(test_db, program.id, level.id, club_today()) is None


@pytest.mark.asyncio
async def test_schedule_then_price_for_as_of_month(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    today = club_today()
    options = finance_service.effective_options(today, has_version=False)
    month = options[0]

    version = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=month,
            prices=await _full_prices(test_db, {(program.id, level.id): 300000}),
            fees=FeesIn(), notify_parents=False,
        ),
        actor_id=None,
    )
    assert version.effective_month == month

    assert await finance_service.price_for(test_db, program.id, level.id, month) == 300000
    # The month before it goes into effect still has no price.
    before = finance_service.month_start(finance_service._add_months(month, -1))
    assert await finance_service.price_for(test_db, program.id, level.id, before) is None


# ── schedule validation ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_schedule_requires_a_price_for_every_open_pair(test_db):
    level = await _level(test_db)
    await _program(test_db, levels=[level])
    today = club_today()
    month = finance_service.effective_options(today, has_version=False)[0]

    with pytest.raises(Exception) as exc_info:
        await finance_service.schedule_tariff(
            test_db, TariffScheduleIn(effective_month=month, prices=[], fees=FeesIn(), notify_parents=False), None,
        )
    assert exc_info.value.status_code == 422
    assert any(level.name in d for d in exc_info.value.details)


@pytest.mark.asyncio
async def test_schedule_unchanged_is_422(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    today = club_today()
    month = finance_service.effective_options(today, has_version=False)[0]
    payload = TariffScheduleIn(
        effective_month=month, prices=await _full_prices(test_db, {(program.id, level.id): 300000}),
        fees=FeesIn(), notify_parents=False,
    )
    await finance_service.schedule_tariff(test_db, payload, None)

    next_month = finance_service.effective_options(today, has_version=True)[0]
    same_payload = payload.model_copy(update={"effective_month": next_month})
    with pytest.raises(Exception) as exc_info:
        await finance_service.schedule_tariff(test_db, same_payload, None)
    assert exc_info.value.status_code == 422
    assert "Belum ada perubahan" in exc_info.value.message


@pytest.mark.asyncio
async def test_schedule_refuses_a_second_scheduled_version(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    today = club_today()
    options = finance_service.effective_options(today, has_version=False)
    first_month = _first_scheduled_option(options, today)
    payload = TariffScheduleIn(
        effective_month=first_month, prices=await _full_prices(test_db, {(program.id, level.id): 300000}),
        fees=FeesIn(), notify_parents=False,
    )
    await finance_service.schedule_tariff(test_db, payload, None)

    second = payload.model_copy(update={
        "effective_month": [o for o in options if o != first_month][0],
        "prices": await _full_prices(test_db, {(program.id, level.id): 400000}),
    })
    with pytest.raises(Exception) as exc_info:
        await finance_service.schedule_tariff(test_db, second, None)
    assert exc_info.value.status_code == 409
    assert "Batalkan jadwal tarif" in exc_info.value.message


@pytest.mark.asyncio
async def test_schedule_rejects_a_month_outside_effective_options(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    with pytest.raises(Exception) as exc_info:
        await finance_service.schedule_tariff(
            test_db,
            TariffScheduleIn(
                effective_month=date(2030, 6, 1),
                prices=[PriceIn(program_id=program.id, class_level_id=level.id, amount=300000)],
                fees=FeesIn(), notify_parents=False,
            ),
            None,
        )
    assert exc_info.value.status_code == 422


# ── cancel ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cancel_only_allowed_while_scheduled(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    today = club_today()
    month = _first_scheduled_option(finance_service.effective_options(today, has_version=False), today)
    version = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=month, prices=await _full_prices(test_db, {(program.id, level.id): 300000}),
            fees=FeesIn(), notify_parents=False,
        ),
        None,
    )
    cancelled = await finance_service.cancel_tariff(test_db, version.id)
    assert cancelled.cancelled_at is not None

    with pytest.raises(Exception) as exc_info:
        await finance_service.cancel_tariff(test_db, version.id)
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_sabotage_cancel_cannot_touch_an_already_berlaku_version(test_db):
    """Sabotage check: only TERJADWAL versions may be cancelled, never the
    one that is already BERLAKU (contract: 'only scheduled versions can be
    cancelled')."""
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    today = club_today()
    month = _first_scheduled_option(finance_service.effective_options(today, has_version=False), today)
    version = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=month, prices=await _full_prices(test_db, {(program.id, level.id): 300000}),
            fees=FeesIn(), notify_parents=False,
        ),
        None,
    )
    # Pretend the month has arrived: this version is now BERLAKU, not TERJADWAL.
    version.effective_month = finance_service.month_start(today)
    await test_db.commit()

    with pytest.raises(Exception) as exc_info:
        await finance_service.cancel_tariff(test_db, version.id)
    assert exc_info.value.status_code == 409


# ── status computation ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_status_berlaku_scheduled_and_selesai(test_db):
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])
    today = club_today()
    today_month = finance_service.month_start(today)
    past_month = finance_service.month_start(finance_service._add_months(today_month, -2))

    old = FinanceTariffVersion(id=uuid.uuid4(), effective_month=past_month, notify_parents=False)
    current = FinanceTariffVersion(id=uuid.uuid4(), effective_month=today_month, notify_parents=False)
    test_db.add_all([old, current])
    await test_db.commit()

    options = finance_service.effective_options(today, has_version=True)
    scheduled_version = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=options[0], prices=await _full_prices(test_db, {(program.id, level.id): 999}),
            fees=FeesIn(), notify_parents=False,
        ),
        None,
    )

    data = await finance_service.get_tariffs(test_db)
    by_id = {h.id: h.status for h in data.history}
    assert by_id[old.id] == "SELESAI"
    assert by_id[current.id] == "BERLAKU"
    assert by_id[scheduled_version.id] == "TERJADWAL"
    assert data.current.id == current.id
    assert data.scheduled.id == scheduled_version.id


# ── notifications ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notify_parents_only_for_changed_pairs_one_per_family(test_db):
    lv1, lv2 = await _level(test_db), await _level(test_db)
    program = await _program(test_db, levels=[lv1, lv2])
    today = club_today()
    month1 = finance_service.effective_options(today, has_version=False)[0]

    v1 = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=month1,
            prices=await _full_prices(test_db, {
                (program.id, lv1.id): 100000, (program.id, lv2.id): 200000,
            }),
            fees=FeesIn(), notify_parents=False,
        ),
        None,
    )
    v1.effective_month = finance_service.month_start(today)
    await test_db.commit()

    child_a = await _member(test_db, level=lv1, program=program)  # price changes
    child_b = await _member(test_db, level=lv2, program=program)  # price unchanged

    month2 = finance_service.effective_options(today, has_version=True)[0]
    v2 = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=month2,
            prices=await _full_prices(test_db, {
                (program.id, lv1.id): 150000, (program.id, lv2.id): 200000,
            }),
            fees=FeesIn(), notify_parents=True,
        ),
        None,
    )
    assert v2.notified_count == 1

    notifs = (
        await test_db.execute(select(Notification).where(Notification.user_id == child_a.account_id))
    ).scalars().all()
    assert len(notifs) == 1
    assert child_a.name in notifs[0].message
    assert "100.000" in notifs[0].message or "100000" in notifs[0].message

    no_notifs = (
        await test_db.execute(select(Notification).where(Notification.user_id == child_b.account_id))
    ).scalars().all()
    assert no_notifs == []


@pytest.mark.asyncio
async def test_sabotage_notify_off_sends_nothing(test_db):
    """Sabotage check: notify_parents=False must send zero notifications,
    even though a price changed."""
    lv1 = await _level(test_db)
    program = await _program(test_db, levels=[lv1])
    today = club_today()
    month1 = finance_service.effective_options(today, has_version=False)[0]
    v1 = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=month1, prices=await _full_prices(test_db, {(program.id, lv1.id): 100000}),
            fees=FeesIn(), notify_parents=False,
        ),
        None,
    )
    v1.effective_month = finance_service.month_start(today)
    await test_db.commit()
    child = await _member(test_db, level=lv1, program=program)

    month2 = finance_service.effective_options(today, has_version=True)[0]
    v2 = await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=month2, prices=await _full_prices(test_db, {(program.id, lv1.id): 150000}),
            fees=FeesIn(), notify_parents=False,
        ),
        None,
    )
    assert v2.notified_count == 0
    notifs = (
        await test_db.execute(select(Notification).where(Notification.user_id == child.account_id))
    ).scalars().all()
    assert notifs == []


# ── HTTP + permissions ───────────────────────────────────────────────────────


def _full_prices_json(pairs: list[dict], overrides: dict[tuple[str, str], int], default: int = 123000) -> list[dict]:
    """Same idea as `_full_prices` but from the GET /tariffs JSON `pairs`
    list, for the HTTP-level tests."""
    return [
        {
            "program_id": pr["program_id"], "class_level_id": pr["class_level_id"],
            "amount": overrides.get((pr["program_id"], pr["class_level_id"]), default),
        }
        for pr in pairs
    ]


@pytest.mark.asyncio
async def test_http_rejects_a_zero_price(async_client, test_db, actor):
    """Rp 0 is not a price: the API answers 422 (contract tarif.md)."""
    headers, _ = await actor()
    level = await _level(test_db)
    await _program(test_db, levels=[level])
    data = (await async_client.get(f"{API}/tariffs", headers=headers)).json()["data"]
    month = data["effective_options"][0]
    res = await async_client.post(
        f"{API}/tariffs",
        json={
            "effective_month": month,
            "prices": _full_prices_json(data["pairs"], {}, default=0),
            "fees": {}, "notify_parents": False,
        },
        headers=headers,
    )
    assert res.status_code == 422, res.text
    assert (await test_db.execute(select(FinanceTariffVersion))).first() is None


@pytest.mark.asyncio
async def test_kpis_with_no_active_athletes(test_db, monkeypatch):
    """No active athletes: no division by zero, average 0, min/max from prices."""
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])

    async def _no_athletes(_db):
        return {}

    monkeypatch.setattr(finance_service, "_active_counts", _no_athletes)
    kpis = (await finance_service.get_tariffs(test_db)).kpis
    assert kpis.active_athletes == 0 and kpis.avg_per_athlete == 0 and kpis.monthly_billing_now == 0
    assert kpis.cheapest_price is None and kpis.most_expensive_price is None

    month = finance_service.effective_options(club_today(), has_version=False)[0]
    await finance_service.schedule_tariff(
        test_db,
        TariffScheduleIn(
            effective_month=month,
            prices=await _full_prices(test_db, {(program.id, level.id): 300000}),
            fees=FeesIn(), notify_parents=False,
        ),
        actor_id=None,
    )
    if month <= finance_service.month_start(club_today()):
        kpis = (await finance_service.get_tariffs(test_db)).kpis
        assert kpis.active_athletes == 0 and kpis.avg_per_athlete == 0
        assert kpis.most_expensive_price >= 300000


@pytest.mark.asyncio
async def test_no_permission_gets_403(async_client, test_db, create_test_user, auth_headers):
    user = await create_test_user(email=f"nop-fin-{uuid.uuid4().hex[:8]}@example.com")
    headers = auth_headers(user)
    assert (await async_client.get(f"{API}/tariffs", headers=headers)).status_code == 403


@pytest.mark.asyncio
async def test_read_only_cannot_schedule(async_client, test_db, actor):
    headers, _ = await actor(perms=("finance.read",))
    level = await _level(test_db)
    await _program(test_db, levels=[level])
    res = await async_client.post(
        f"{API}/tariffs",
        json={"effective_month": "2099-01-01", "prices": [], "fees": {}, "notify_parents": False},
        headers=headers,
    )
    assert res.status_code == 403


@pytest.mark.asyncio
async def test_full_http_flow_schedule_get_cancel(async_client, test_db, actor):
    headers, _ = await actor()
    level = await _level(test_db)
    program = await _program(test_db, levels=[level])

    res = await async_client.get(f"{API}/tariffs", headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["current"] is None and data["scheduled"] is None
    today = club_today()
    month = _first_scheduled_option([date.fromisoformat(o) for o in data["effective_options"]], today).isoformat()
    assert any(pr["class_level_id"] == str(level.id) for pr in data["pairs"])

    res = await async_client.post(
        f"{API}/tariffs",
        json={
            "effective_month": month,
            "prices": _full_prices_json(data["pairs"], {(str(program.id), str(level.id)): 250000}),
            "fees": {"privat_sesi": 450000, "fun_holiday": 450000, "street_rolling": 100000, "denda": None},
            "notify_parents": False,
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text
    version_id = res.json()["data"]["id"]
    assert res.json()["data"]["status"] == "TERJADWAL"

    res = await async_client.get(f"{API}/tariffs", headers=headers)
    data = res.json()["data"]
    assert data["scheduled"]["id"] == version_id

    res = await async_client.post(f"{API}/tariffs/{version_id}/cancel", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "DIBATALKAN"

    res = await async_client.get(f"{API}/tariffs", headers=headers)
    data = res.json()["data"]
    assert data["scheduled"] is None
    history_status = {h["id"]: h["status"] for h in data["history"]}
    assert history_status[version_id] == "DIBATALKAN"


@pytest.mark.asyncio
async def test_sabotage_closed_pair_is_never_charged_or_required(async_client, test_db, actor):
    """Sabotage check: a class level the program does NOT list must stay
    closed (greyed out, not stored) — schedule must not require (or accept)
    a price for it."""
    headers, _ = await actor()
    open_level = await _level(test_db)
    closed_level = await _level(test_db)
    program = await _program(test_db, levels=[open_level])  # closed_level not attached

    res = await async_client.get(f"{API}/tariffs", headers=headers)
    pairs = res.json()["data"]["pairs"]
    assert all(pr["class_level_id"] != str(closed_level.id) for pr in pairs)

    month = res.json()["data"]["effective_options"][0]
    res = await async_client.post(
        f"{API}/tariffs",
        json={
            "effective_month": month,
            "prices": _full_prices_json(pairs, {(str(program.id), str(open_level.id)): 250000}),
            "fees": {}, "notify_parents": False,
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text

    res = await async_client.get(f"{API}/tariffs", headers=headers)
    pairs = res.json()["data"]["pairs"]
    assert all(pr["class_level_id"] != str(closed_level.id) for pr in pairs)


# ── seed: permissions + menu ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_seed_creates_finance_permissions_super_admin_only(test_db):
    from app.core.seed import seed_permissions, seed_role_permissions, seed_roles
    from app.models.rbac import Permission, Role, RolePermission

    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)

    slugs = {
        p.slug for p in (await test_db.execute(select(Permission).where(
            Permission.slug.in_(["finance.read", "finance.update"])
        ))).scalars().all()
    }
    assert slugs == {"finance.read", "finance.update"}

    async def _role_slugs(role_slug: str) -> set[str]:
        role = (await test_db.execute(select(Role).where(Role.slug == role_slug))).scalar_one()
        perm_ids = {
            rp.permission_id for rp in (
                await test_db.execute(select(RolePermission).where(RolePermission.role_id == role.id))
            ).scalars().all()
        }
        all_perms = {p.id: p.slug for p in (await test_db.execute(select(Permission))).scalars().all()}
        return {all_perms[pid] for pid in perm_ids if pid in all_perms}

    assert {"finance.read", "finance.update"} <= await _role_slugs("super-admin")
    assert "finance.read" not in await _role_slugs("coach")
    assert "finance.read" not in await _role_slugs("head-coach")


@pytest.mark.asyncio
async def test_seed_menu_has_keuangan_gated_on_finance_read(test_db):
    from app.core.seed import seed_menus, seed_permissions, seed_roles
    from app.models.menu import Menu

    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_menus(test_db)

    menu = (
        await test_db.execute(select(Menu).where(Menu.path == "/keuangan/tarif"))
    ).scalar_one_or_none()
    assert menu is not None
    assert menu.required_permission == "finance.read"


# ── billed_monthly (owner fix 25 Des 2026) ──────────────────────────────────


@pytest.mark.asyncio
async def test_seasonal_and_event_programs_are_excluded_by_default(test_db):
    """Fun Holiday (seasonal) / Street Rolling (event): per-participant fee,
    never in the monthly tariff matrix, with no explicit override needed."""
    level = await _level(test_db)
    seasonal = await _program(test_db, levels=[level], kind="seasonal", name=_name("FinProg funholiday"))
    event = await _program(test_db, levels=[level], kind="event", name=_name("FinProg streetrolling"))

    pairs = await finance_service._open_pairs(test_db)
    ids = {p.id for p, _lv in pairs}
    assert seasonal.id not in ids
    assert event.id not in ids


@pytest.mark.asyncio
async def test_sabotage_a_regular_program_with_billed_monthly_false_is_excluded(test_db):
    """Sabotage check: 'Latihan bersama semua level' is kind='regular' but
    must stay OUT of the tariff matrix — billed_monthly, not kind, decides."""
    level = await _level(test_db)
    folded_in = await _program(
        test_db, levels=[level], kind="regular", billed_monthly=False,
        name=_name("FinProg latihan-bersama"),
    )
    billed_regular = await _program(test_db, levels=[level], kind="regular")

    pairs = await finance_service._open_pairs(test_db)
    ids = {p.id for p, _lv in pairs}
    assert folded_in.id not in ids
    assert billed_regular.id in ids


@pytest.mark.asyncio
async def test_private_program_is_billed_monthly_by_default(test_db):
    level = await _level(test_db)
    privat = await _program(test_db, levels=[level], kind="private")
    pairs = await finance_service._open_pairs(test_db)
    assert privat.id in {p.id for p, _lv in pairs}


@pytest.mark.asyncio
async def test_seed_training_sets_billed_monthly_per_program(test_db):
    """The real prod program set (contract owner fix): Weekday/Weekend/
    Privat billed, Fun Holiday/Street Rolling not, and 'Latihan bersama
    semua level' explicitly folded into Weekday/Weekend despite being
    kind='regular'."""
    await seed_training(test_db)
    rows = {p.name: p for p in (await test_db.execute(select(Program))).scalars().all()}

    assert rows["Reguler Weekday"].billed_monthly is True
    assert rows["Reguler Weekend"].billed_monthly is True
    assert rows["Privat"].billed_monthly is True
    assert rows["Fun Holiday"].billed_monthly is False
    assert rows["Street Rolling"].billed_monthly is False
    assert rows["Latihan bersama semua level"].billed_monthly is False
    assert rows["Latihan bersama semua level"].kind == "regular"  # still regular, just not billed


@pytest.mark.asyncio
async def test_toggling_billed_monthly_via_training_update_endpoint(async_client, test_db, actor):
    """Kelola pelatihan can flip the flag later (contract: 'expose it ...
    so Kelola pelatihan can toggle it later')."""
    from app.core.seed import seed_permissions, seed_roles
    from app.models.rbac import Permission, RolePermission, UserRole

    await seed_permissions(test_db)
    await seed_roles(test_db)

    headers, user = await actor(perms=("finance.read", "finance.update"))
    # Give the same actor training.update too, so one session can both
    # toggle the program and read the tariff matrix.
    perm = (
        await test_db.execute(select(Permission).where(Permission.slug == "training.update"))
    ).scalar_one()
    role_id = (
        await test_db.execute(select(UserRole.role_id).where(UserRole.user_id == user.id))
    ).scalar_one()
    test_db.add(RolePermission(role_id=role_id, permission_id=perm.id))
    await test_db.commit()

    level = await _level(test_db)
    program = await _program(test_db, levels=[level])  # billed_monthly=True by default
    assert program.id in {p.id for p, _lv in (await finance_service._open_pairs(test_db))}

    res = await async_client.patch(
        f"/api/v1/training/programs/{program.id}", json={"billed_monthly": False}, headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["billed_monthly"] is False

    pairs = await finance_service._open_pairs(test_db)
    assert program.id not in {p.id for p, _lv in pairs}

    res = await async_client.patch(
        f"/api/v1/training/programs/{program.id}", json={"billed_monthly": True}, headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["billed_monthly"] is True
    pairs = await finance_service._open_pairs(test_db)
    assert program.id in {p.id for p, _lv in pairs}
