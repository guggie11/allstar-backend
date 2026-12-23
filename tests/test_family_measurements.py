"""Komposisi tubuh (desain v6, papan 3.5): /api/v1/family measurements."""
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.api.v1.registration.service import club_today
from app.models.audit import AuditLog
from app.models.family import AthleteMeasurement
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import Program, Venue
from app.models.user import User

API = "/api/v1/family"


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("fammeas-%@example.com"))))]
    athletes = [a for a, in (await test_db.execute(select(Athlete.id).where(Athlete.account_id.in_(users))))]
    await test_db.execute(delete(AthleteMeasurement).where(AthleteMeasurement.athlete_id.in_(athletes)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("FamMeas prog %"))))]
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(Venue).where(Venue.name.like("FamMeas venue %")))
    await test_db.commit()


async def _program(test_db) -> uuid.UUID:
    venue = Venue(id=uuid.uuid4(), name=f"FamMeas venue {uuid.uuid4().hex[:6]}")
    prog = Program(id=uuid.uuid4(), name=f"FamMeas prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add_all([venue, prog])
    await test_db.commit()
    return prog.id


async def _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, program_id, **kw):
    email = f"fammeas-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email)
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name=kw.pop("name", "Medina Qurani"),
        birth_date=kw.pop("birth_date", date(2016, 5, 2)), sex="P", experience="none", gear="advice",
        program_id=program_id, status="pending", reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}", media_consent=False,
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


async def _post(client, headers, athlete_id, **body):
    return await client.post(f"{API}/athletes/{athlete_id}/measurements", headers=headers, json=body)


async def _patch(client, headers, athlete_id, mid, **body):
    return await client.patch(f"{API}/athletes/{athlete_id}/measurements/{mid}", headers=headers, json=body)


async def _delete(client, headers, athlete_id, mid):
    return await client.delete(f"{API}/athletes/{athlete_id}/measurements/{mid}", headers=headers)


async def _get(client, headers, athlete_id):
    return await client.get(f"{API}/athletes/{athlete_id}/measurements", headers=headers)


def _basic(date_str="2026-07-12", weight_kg=26.1, **extra):
    return {"date": date_str, "weight_kg": weight_kg, **extra}


# ── Ownership on every endpoint ──────────────────────────────────────────────

async def test_ownership_404_on_every_endpoint(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _post(async_client, headers, athlete.id, **_basic())
    assert created.status_code == 201, created.text
    mid = created.json()["data"]["id"]

    _, _, other_headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)

    res = await _get(async_client, other_headers, athlete.id)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await _post(async_client, other_headers, athlete.id, **_basic(date_str="2026-08-01"))
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await _patch(async_client, other_headers, athlete.id, mid, weight_kg=27.0)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await _delete(async_client, other_headers, athlete.id, mid)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"


async def test_sibling_measurement_is_404_via_wrong_athlete_url(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    user, athlete_a, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    athlete_b = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name="Adik Konkuren",
        birth_date=date(2018, 3, 1), sex="L", experience="none", gear="advice",
        program_id=prog, status="pending", reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}", media_consent=False,
    )
    test_db.add(athlete_b)
    await test_db.commit()
    await test_db.refresh(athlete_b)

    created = await _post(async_client, headers, athlete_b.id, **_basic())
    mb = created.json()["data"]["id"]

    res = await _patch(async_client, headers, athlete_a.id, mb, weight_kg=27.0)
    assert res.status_code == 404 and res.json()["error"]["code"] == "MEASUREMENT_NOT_FOUND"

    res = await _delete(async_client, headers, athlete_a.id, mb)
    assert res.status_code == 404 and res.json()["error"]["code"] == "MEASUREMENT_NOT_FOUND"


async def test_second_linked_parent_has_full_access(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, athlete, _ = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    second = await create_test_user(email=f"fammeas-{uuid.uuid4().hex[:10]}@example.com")
    test_db.add(RegistrantProfile(user_id=second.id, kind="parent", phone="081200000000", relation="Ayah", family_owner_id=owner.id))
    await test_db.commit()
    headers2 = auth_headers(second)
    csrf = uuid.uuid4().hex
    async_client.cookies.set("csrf_token", csrf)
    headers2["X-CSRF-Token"] = csrf

    res = await _post(async_client, headers2, athlete.id, **_basic())
    assert res.status_code == 201, res.text


# ── Ranges (boundaries in/out) ───────────────────────────────────────────────

@pytest.mark.parametrize(("height_cm", "ok"), [(49.9, False), (50.0, True), (220.0, True), (220.1, False)])
async def test_height_range_boundaries(async_client, test_db, create_test_user, auth_headers, height_cm, ok):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, **_basic(height_cm=height_cm))
    if ok:
        assert res.status_code == 201, res.text
    else:
        assert res.status_code == 422 and res.json()["error"]["code"] == "HEIGHT_OUT_OF_RANGE"


@pytest.mark.parametrize(("weight_kg", "ok"), [(4.9, False), (5.0, True), (150.0, True), (150.1, False)])
async def test_weight_range_boundaries(async_client, test_db, create_test_user, auth_headers, weight_kg, ok):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, date="2026-07-12", weight_kg=weight_kg)
    if ok:
        assert res.status_code == 201, res.text
    else:
        assert res.status_code == 422 and res.json()["error"]["code"] == "WEIGHT_OUT_OF_RANGE"


@pytest.mark.parametrize(("fat_pct", "ok"), [(1.9, False), (2.0, True), (60.0, True), (60.1, False)])
async def test_fat_range_boundaries(async_client, test_db, create_test_user, auth_headers, fat_pct, ok):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, **_basic(fat_pct=fat_pct))
    if ok:
        assert res.status_code == 201, res.text
    else:
        assert res.status_code == 422 and res.json()["error"]["code"] == "FAT_OUT_OF_RANGE"


async def test_weight_required(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, date="2026-07-12")
    assert res.status_code == 422 and res.json()["error"]["code"] == "WEIGHT_REQUIRED"


async def test_muscle_must_be_less_than_weight(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, **_basic(weight_kg=26.0, muscle_kg=26.0))
    assert res.status_code == 422 and res.json()["error"]["code"] == "MUSCLE_OUT_OF_RANGE"
    res = await _post(async_client, headers, athlete.id, **_basic(weight_kg=26.0, muscle_kg=0))
    assert res.status_code == 422 and res.json()["error"]["code"] == "MUSCLE_OUT_OF_RANGE"


async def test_skeletal_must_be_less_or_equal_muscle_and_less_than_weight(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, **_basic(weight_kg=26.0, muscle_kg=20.0, skeletal_kg=20.1))
    assert res.status_code == 422 and res.json()["error"]["code"] == "SKELETAL_OUT_OF_RANGE"
    res = await _post(async_client, headers, athlete.id, **_basic(weight_kg=26.0, skeletal_kg=26.0))
    assert res.status_code == 422 and res.json()["error"]["code"] == "SKELETAL_OUT_OF_RANGE"
    ok = await _post(async_client, headers, athlete.id, **_basic(weight_kg=26.0, muscle_kg=20.0, skeletal_kg=20.0))
    assert ok.status_code == 201, ok.text


async def test_measured_by_too_long(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, **_basic(measured_by="A" * 61))
    assert res.status_code == 422 and res.json()["error"]["code"] == "MEASURED_BY_TOO_LONG"


# ── Date validity ─────────────────────────────────────────────────────────────

async def test_date_future_rejected(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    tomorrow = (club_today() + timedelta(days=1)).isoformat()
    res = await _post(async_client, headers, athlete.id, date=tomorrow, weight_kg=26.0)
    assert res.status_code == 422 and res.json()["error"]["code"] == "MEASUREMENT_DATE_INVALID"


async def test_date_before_birth_rejected(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog, birth_date=date(2016, 5, 2),
    )
    res = await _post(async_client, headers, athlete.id, date="2016-01-01", weight_kg=26.0)
    assert res.status_code == 422 and res.json()["error"]["code"] == "MEASUREMENT_DATE_INVALID"


async def test_date_before_2000_rejected(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog, birth_date=date(1990, 1, 1),
    )
    res = await _post(async_client, headers, athlete.id, date="1999-12-31", weight_kg=26.0)
    assert res.status_code == 422 and res.json()["error"]["code"] == "MEASUREMENT_DATE_INVALID"


async def test_duplicate_date_409(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = await _post(async_client, headers, athlete.id, **_basic())
    assert first.status_code == 201, first.text
    again = await _post(async_client, headers, athlete.id, **_basic(weight_kg=27.0))
    assert again.status_code == 409 and again.json()["error"]["code"] == "MEASUREMENT_DATE_EXISTS"


# ── BMI / carried height / no-height-ever ────────────────────────────────────

async def test_bmi_with_carried_height_and_flag(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = await _post(async_client, headers, athlete.id, date="2026-07-12", weight_kg=26.1, height_cm=131.0)
    assert first.status_code == 201, first.text
    second = await _post(async_client, headers, athlete.id, date="2026-08-09", weight_kg=26.4)
    assert second.status_code == 201, second.text
    data = second.json()["data"]
    assert data["height_cm"] is None
    assert data["height_used_cm"] == 131.0
    assert data["height_carried"] is True
    expected_bmi = round(26.4 / (1.31 ** 2), 1)
    assert data["bmi"] == expected_bmi


async def test_no_height_ever_bmi_null(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, **_basic())
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["bmi"] is None
    assert data["height_used_cm"] is None
    assert data["height_carried"] is False


async def test_fat_kg_derivation(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, **_basic(weight_kg=26.1, fat_pct=19.4))
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["fat_kg"] == round(26.1 * 19.4 / 100, 1)


# ── Deltas (TETAP, up/down, null when no previous) ───────────────────────────

async def test_delta_skips_a_middle_point_missing_that_value(async_client, test_db, create_test_user, auth_headers):
    """contract §API: delta is THIS minus the previous measurement that HAS

    that value — not just the row right before it. A middle record with no
    fat_pct must be skipped, not treated as "no previous value at all".
    """
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    await _post(async_client, headers, athlete.id, date="2026-07-12", weight_kg=26.0, fat_pct=20.0)
    await _post(async_client, headers, athlete.id, date="2026-08-09", weight_kg=26.2)  # no fat_pct this time
    await _post(async_client, headers, athlete.id, date="2026-09-13", weight_kg=26.4, fat_pct=19.0)
    res = await _get(async_client, headers, athlete.id)
    assert res.status_code == 200, res.text
    # 19.0 - 20.0 = -1.0, skipping the middle (null) record, not just TETAP/None.
    assert res.json()["data"]["latest"]["deltas"]["fat_pct"] == "↓ 1,0"


async def test_deltas_tetap_up_down_and_null(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    await _post(async_client, headers, athlete.id, date="2026-07-12", weight_kg=26.1, height_cm=131.0, fat_pct=19.4)
    await _post(async_client, headers, athlete.id, date="2026-08-09", weight_kg=26.1, height_cm=131.2, fat_pct=19.1)
    res = await _get(async_client, headers, athlete.id)
    assert res.status_code == 200, res.text
    latest = res.json()["data"]["latest"]
    assert latest["deltas"]["weight"] == "TETAP"  # |26.1 - 26.1| < 0.05
    assert latest["deltas"]["fat_pct"] == "↓ 0,3"

    first_get = res.json()["data"]["series"][0]
    assert first_get["id"] is not None  # sanity: series populated oldest->newest

    # First-ever measurement: no previous -> every delta null.
    _, athlete2, headers2 = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    await _post(async_client, headers2, athlete2.id, **_basic())
    res2 = await _get(async_client, headers2, athlete2.id)
    latest2 = res2.json()["data"]["latest"]
    assert all(v is None for v in latest2["deltas"].values())


# ── PATCH clearing optional fields ───────────────────────────────────────────

async def test_patch_clears_optional_fields_with_null(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _post(
        async_client, headers, athlete.id,
        **_basic(height_cm=131.0, fat_pct=19.4, muscle_kg=20.0, skeletal_kg=10.0, measured_by="Coach Sandri"),
    )
    assert created.status_code == 201, created.text
    mid = created.json()["data"]["id"]

    res = await _patch(
        async_client, headers, athlete.id, mid,
        height_cm=None, fat_pct=None, muscle_kg=None, skeletal_kg=None, measured_by=None,
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["height_cm"] is None
    assert data["fat_pct"] is None
    assert data["muscle_kg"] is None
    assert data["skeletal_kg"] is None
    assert data["measured_by"] is None
    assert data["weight_kg"] == 26.1  # untouched field, not sent in PATCH


async def test_patch_partial_leaves_other_fields_untouched(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _post(async_client, headers, athlete.id, **_basic(height_cm=131.0, measured_by="Coach Sandri"))
    mid = created.json()["data"]["id"]
    res = await _patch(async_client, headers, athlete.id, mid, weight_kg=26.5)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["weight_kg"] == 26.5
    assert data["height_cm"] == 131.0
    assert data["measured_by"] == "Coach Sandri"


async def test_patch_weight_cannot_be_cleared(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _post(async_client, headers, athlete.id, **_basic())
    mid = created.json()["data"]["id"]
    res = await _patch(async_client, headers, athlete.id, mid, weight_kg=None)
    assert res.status_code == 422 and res.json()["error"]["code"] == "WEIGHT_REQUIRED"


async def test_patch_date_to_existing_date_409(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    await _post(async_client, headers, athlete.id, date="2026-07-12", weight_kg=26.1)
    second = await _post(async_client, headers, athlete.id, date="2026-08-09", weight_kg=26.4)
    mid2 = second.json()["data"]["id"]
    res = await _patch(async_client, headers, athlete.id, mid2, date="2026-07-12")
    assert res.status_code == 409 and res.json()["error"]["code"] == "MEASUREMENT_DATE_EXISTS"


# ── Delete ────────────────────────────────────────────────────────────────────

async def test_delete_measurement(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _post(async_client, headers, athlete.id, **_basic())
    mid = created.json()["data"]["id"]
    res = await _delete(async_client, headers, athlete.id, mid)
    assert res.status_code == 200, res.text
    res2 = await _get(async_client, headers, athlete.id)
    assert res2.json()["data"]["latest"] is None


# ── Audit without values ──────────────────────────────────────────────────────

async def test_audit_logs_field_names_not_values(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    user, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _post(async_client, headers, athlete.id, **_basic(height_cm=131.0, measured_by="Coach Sandri"))
    assert res.status_code == 201, res.text

    logs = (
        await test_db.execute(select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.action == "add_measurement"))
    ).scalars().all()
    assert len(logs) == 1
    new_value = logs[0].new_value
    assert new_value == {
        "has_height": True, "has_fat": False, "has_muscle": False, "has_skeletal": False, "has_measured_by": True,
    }
    blob = str(new_value)
    assert "131" not in blob
    assert "Coach Sandri" not in blob
    assert "26.1" not in blob and "26,1" not in blob
