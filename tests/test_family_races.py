"""Riwayat lomba (desain v6, papan 3.6): /api/v1/family races."""
import io
import uuid
from datetime import date, timedelta

import pytest
from PIL import Image
from sqlalchemy import delete, select

from app.api.v1.registration.service import club_today
from app.core import storage
from app.models.audit import AuditLog
from app.models.family import AthleteFile, AthleteRace, AthleteRaceResult
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import Program, Venue
from app.models.user import User

API = "/api/v1/family"


@pytest.fixture(autouse=True)
async def _cleanup(test_db, tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PRIVATE_UPLOAD_DIR", str(tmp_path))
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("famrace-%@example.com"))))]
    athletes = [a for a, in (await test_db.execute(select(Athlete.id).where(Athlete.account_id.in_(users))))]
    races = [r for r, in (await test_db.execute(select(AthleteRace.id).where(AthleteRace.athlete_id.in_(athletes))))]
    await test_db.execute(delete(AthleteFile).where(AthleteFile.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteRaceResult).where(AthleteRaceResult.race_id.in_(races)))
    await test_db.execute(delete(AthleteRace).where(AthleteRace.id.in_(races)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("FamRace prog %"))))]
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(Venue).where(Venue.name.like("FamRace venue %")))
    await test_db.commit()


async def _program(test_db) -> uuid.UUID:
    venue = Venue(id=uuid.uuid4(), name=f"FamRace venue {uuid.uuid4().hex[:6]}")
    prog = Program(id=uuid.uuid4(), name=f"FamRace prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add_all([venue, prog])
    await test_db.commit()
    return prog.id


async def _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, program_id, **kw):
    email = f"famrace-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email)
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name=kw.pop("name", "Medina Qurani"),
        birth_date=date(2016, 5, 2), sex="P", experience="none", gear="advice",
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


def _plain_jpeg(size=(40, 20)) -> bytes:
    img = Image.new("RGB", size, (200, 40, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _pdf_bytes() -> bytes:
    return b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


async def _report(client, headers, athlete_id, **body):
    return await client.post(f"{API}/athletes/{athlete_id}/races/results", headers=headers, json=body)


def _sprint(name="Kejuaraan Antarklub", race_date="2026-11-29", seconds=24.8, **extra):
    return {"name": name, "date": race_date, "event": "sprint_200", "time_seconds": seconds, **extra}


def _slalom(name="Open Slalom", race_date="2026-07-06", result_text="Skor 7,2", **extra):
    return {"name": name, "date": race_date, "event": "classic_slalom", "result_text": result_text, **extra}


# ── Ownership on every endpoint ──────────────────────────────────────────────

async def test_ownership_404_on_every_endpoint(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    assert created.status_code == 201, created.text
    race = created.json()["data"]
    result_id = race["results"][0]["id"]

    _, _, other_headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)

    res = await async_client.get(f"{API}/athletes/{athlete.id}/races", headers=other_headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await _report(async_client, other_headers, athlete.id, **_sprint())
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await async_client.patch(f"{API}/athletes/{athlete.id}/races/{race['id']}", headers=other_headers, json={"name": "x"})
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await async_client.patch(
        f"{API}/athletes/{athlete.id}/races/{race['id']}/results/{result_id}", headers=other_headers, json={"rank": 1},
    )
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await async_client.delete(f"{API}/athletes/{athlete.id}/races/{race['id']}/results/{result_id}", headers=other_headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await async_client.delete(f"{API}/athletes/{athlete.id}/races/{race['id']}", headers=other_headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"


async def test_sibling_race_is_404_via_wrong_athlete_url(async_client, test_db, create_test_user, auth_headers):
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

    created = await _report(async_client, headers, athlete_b.id, **_sprint())
    race_b = created.json()["data"]

    res = await async_client.patch(f"{API}/athletes/{athlete_a.id}/races/{race_b['id']}", headers=headers, json={"name": "x"})
    assert res.status_code == 404 and res.json()["error"]["code"] == "RACE_NOT_FOUND"

    res = await async_client.delete(f"{API}/athletes/{athlete_a.id}/races/{race_b['id']}", headers=headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "RACE_NOT_FOUND"


async def test_second_linked_parent_has_full_access(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, athlete, _ = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    second = await create_test_user(email=f"famrace-{uuid.uuid4().hex[:10]}@example.com")
    test_db.add(RegistrantProfile(user_id=second.id, kind="parent", phone="081200000000", relation="Ayah", family_owner_id=owner.id))
    await test_db.commit()
    headers2 = auth_headers(second)
    csrf = uuid.uuid4().hex
    async_client.cookies.set("csrf_token", csrf)
    headers2["X-CSRF-Token"] = csrf

    res = await _report(async_client, headers2, athlete.id, **_sprint())
    assert res.status_code == 201, res.text


# ── Find-or-create merge (case/space-insensitive) ───────────────────────────

async def test_same_race_name_case_and_space_insensitive_merges(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = await _report(async_client, headers, athlete.id, **_sprint(name="Kejuaraan  Antarklub Seri 3"))
    assert first.status_code == 201, first.text
    second = await _report(
        async_client, headers, athlete.id,
        **_slalom(name="  kejuaraan antarklub seri 3  ", race_date="2026-11-29", event="classic_slalom"),
    )
    assert second.status_code == 201, second.text
    assert first.json()["data"]["id"] == second.json()["data"]["id"]

    rows = (await test_db.execute(select(AthleteRace).where(AthleteRace.athlete_id == athlete.id))).scalars().all()
    assert len(rows) == 1
    assert second.json()["data"]["discipline"] == "Campuran"


async def test_race_event_exists_409(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = await _report(async_client, headers, athlete.id, **_sprint())
    assert first.status_code == 201, first.text
    again = await _report(async_client, headers, athlete.id, **_sprint(seconds=25.0))
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "RACE_EVENT_EXISTS"


# ── Validation ───────────────────────────────────────────────────────────────

async def test_race_name_required(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, name="  ", date="2026-01-01", event="sprint_200", time_seconds=20)
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_NAME_REQUIRED"
    assert res.json()["error"]["message"] == "Isi nama lomba dulu."


@pytest.mark.parametrize("bad_date", ["not-a-date", "1999-12-31"])
async def test_race_date_invalid(async_client, test_db, create_test_user, auth_headers, bad_date):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, name="Lomba X", date=bad_date, event="sprint_200", time_seconds=20)
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_DATE_INVALID"


async def test_race_date_future_rejected(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    tomorrow = (club_today() + timedelta(days=1)).isoformat()
    res = await _report(async_client, headers, athlete.id, name="Lomba X", date=tomorrow, event="sprint_200", time_seconds=20)
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_DATE_INVALID"


async def test_timed_event_requires_time_seconds(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, name="Lomba X", date="2026-01-01", event="sprint_200")
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_TIME_REQUIRED"


async def test_free_text_event_requires_result_text(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, name="Lomba X", date="2026-01-01", event="classic_slalom")
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_RESULT_REQUIRED"


@pytest.mark.parametrize(("rank", "field_size"), [(0, None), (2, 1)])
async def test_rank_and_field_size_bounds(async_client, test_db, create_test_user, auth_headers, rank, field_size):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(
        async_client, headers, athlete.id, **_sprint(rank=rank, field_size=field_size),
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_RANK_INVALID"


async def test_medal_check_constraint(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, **_sprint(medal="platinum"))
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_MEDAL_INVALID"


# ── Length limits (name/location/result_text): clean 422, not raw pydantic ──

async def test_race_name_too_long_on_create(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, **_sprint(name="A" * 151))
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_NAME_TOO_LONG"
    assert res.json()["error"]["message"] == "Nama lomba terlalu panjang (maks. 150 huruf)."


async def test_race_name_exactly_150_is_ok(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, **_sprint(name="A" * 150))
    assert res.status_code == 201, res.text


async def test_race_name_too_long_on_update(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    race_id = created.json()["data"]["id"]
    res = await async_client.patch(f"{API}/athletes/{athlete.id}/races/{race_id}", headers=headers, json={"name": "B" * 151})
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_NAME_TOO_LONG"
    assert res.json()["error"]["message"] == "Nama lomba terlalu panjang (maks. 150 huruf)."

    res = await async_client.patch(f"{API}/athletes/{athlete.id}/races/{race_id}", headers=headers, json={"name": "B" * 150})
    assert res.status_code == 200, res.text


async def test_race_location_too_long(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, **_sprint(location="L" * 151))
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_LOCATION_TOO_LONG"
    assert res.json()["error"]["message"] == "Lokasi terlalu panjang (maks. 150 huruf)."

    created = await _report(async_client, headers, athlete.id, **_sprint(name="Lomba Lokasi OK"))
    race_id = created.json()["data"]["id"]
    res = await async_client.patch(
        f"{API}/athletes/{athlete.id}/races/{race_id}", headers=headers, json={"location": "L" * 151},
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_LOCATION_TOO_LONG"


async def test_race_result_text_too_long(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, **_slalom(result_text="R" * 51))
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_RESULT_TOO_LONG"
    assert res.json()["error"]["message"] == "Hasil lomba terlalu panjang (maks. 50 huruf)."

    ok = await _report(async_client, headers, athlete.id, **_slalom(name="Slalom OK", result_text="R" * 50))
    assert ok.status_code == 201, ok.text

    race_id = ok.json()["data"]["id"]
    result_id = ok.json()["data"]["results"][0]["id"]
    res = await async_client.patch(
        f"{API}/athletes/{athlete.id}/races/{race_id}/results/{result_id}", headers=headers,
        json={"result_text": "S" * 51},
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_RESULT_TOO_LONG"


# ── Stats, PB, pb_chart ──────────────────────────────────────────────────────

async def test_medal_counts_and_pb(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    await _report(async_client, headers, athlete.id, **_sprint(name="A", race_date="2025-03-16", seconds=28.1, medal=None))
    await _report(async_client, headers, athlete.id, **_sprint(name="B", race_date="2025-11-23", seconds=26.4, medal="perak"))
    await _report(async_client, headers, athlete.id, **_sprint(name="C", race_date="2026-07-20", seconds=25.7, medal="perunggu"))
    await _report(async_client, headers, athlete.id, **_sprint(name="D", race_date="2026-11-29", seconds=24.8, medal="emas"))

    page = (await async_client.get(f"{API}/athletes/{athlete.id}/races", headers=headers)).json()["data"]
    assert page["stats"]["medals"] == {"emas": 1, "perak": 1, "perunggu": 1}
    assert page["stats"]["races"] == 4
    assert page["stats"]["pb_200"]["ms"] == 24800
    assert page["years"] == [2026, 2025]

    pb_chart = page["pb_chart"]
    assert [p["ms"] for p in pb_chart] == [28100, 26400, 25700, 24800]
    assert pb_chart == sorted(pb_chart, key=lambda p: p["date"])


async def test_pb_baru_not_on_first_result_and_not_on_tie(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = await _report(async_client, headers, athlete.id, **_sprint(name="A", race_date="2025-03-16", seconds=28.1))
    assert first.json()["data"]["results"][0]["is_pb_new"] is False

    tie = await _report(async_client, headers, athlete.id, **_sprint(name="B", race_date="2025-11-23", seconds=28.1))
    assert tie.json()["data"]["results"][0]["is_pb_new"] is False

    faster = await _report(async_client, headers, athlete.id, **_sprint(name="C", race_date="2026-07-20", seconds=25.7))
    assert faster.json()["data"]["results"][0]["is_pb_new"] is True

    page = (await async_client.get(f"{API}/athletes/{athlete.id}/races", headers=headers)).json()["data"]
    flags = {r["name"]: r["results"][0]["is_pb_new"] for r in page["races"]}
    assert flags == {"A": False, "B": False, "C": True}


# ── Delete last result deletes race + files ─────────────────────────────────

async def test_delete_last_result_deletes_race_and_files(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    race = created.json()["data"]
    result_id = race["results"][0]["id"]

    file_res = await async_client.post(
        f"{API}/athletes/{athlete.id}/races/{race['id']}/files", headers=headers,
        files={"file": ("x.jpg", _plain_jpeg(), "image/jpeg")},
    )
    assert file_res.status_code == 201, file_res.text
    file_id = file_res.json()["data"]["id"]
    path = storage.file_path(athlete.id, uuid.UUID(file_id), "jpg")
    assert path.exists()

    res = await async_client.delete(f"{API}/athletes/{athlete.id}/races/{race['id']}/results/{result_id}", headers=headers)
    assert res.status_code == 200, res.text
    assert not path.exists()

    remaining = (await test_db.execute(select(AthleteRace).where(AthleteRace.id == uuid.UUID(race["id"])))).scalar_one_or_none()
    assert remaining is None


async def test_delete_race_removes_files(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    race = created.json()["data"]
    file_res = await async_client.post(
        f"{API}/athletes/{athlete.id}/races/{race['id']}/files", headers=headers,
        files={"file": ("x.pdf", _pdf_bytes(), "application/pdf")},
    )
    file_id = file_res.json()["data"]["id"]
    path = storage.file_path(athlete.id, uuid.UUID(file_id), "pdf")
    assert path.exists()

    res = await async_client.delete(f"{API}/athletes/{athlete.id}/races/{race['id']}", headers=headers)
    assert res.status_code == 200, res.text
    assert not path.exists()


# ── File limit, headers ──────────────────────────────────────────────────────

async def test_race_file_limit_of_3(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    race_id = created.json()["data"]["id"]
    for _ in range(3):
        res = await async_client.post(
            f"{API}/athletes/{athlete.id}/races/{race_id}/files", headers=headers,
            files={"file": ("x.jpg", _plain_jpeg(), "image/jpeg")},
        )
        assert res.status_code == 201, res.text
    res = await async_client.post(
        f"{API}/athletes/{athlete.id}/races/{race_id}/files", headers=headers,
        files={"file": ("x.jpg", _plain_jpeg(), "image/jpeg")},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "RACE_FILE_LIMIT"


async def test_race_file_headers(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    race_id = created.json()["data"]["id"]
    up = await async_client.post(
        f"{API}/athletes/{athlete.id}/races/{race_id}/files", headers=headers,
        files={"file": ("x.pdf", _pdf_bytes(), "application/pdf")},
    )
    file_id = up.json()["data"]["id"]
    res = await async_client.get(f"{API}/athletes/{athlete.id}/races/{race_id}/files/{file_id}", headers=headers)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["content-security-policy"] == "sandbox"


# ── Audit without free text ──────────────────────────────────────────────────

async def test_audit_has_no_race_name_or_result_text(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    secret_name = "Rahasia Kejuaraan Spesial"
    await _report(async_client, headers, athlete.id, **_sprint(name=secret_name))
    row = (
        await test_db.execute(select(AuditLog).where(AuditLog.module == "family", AuditLog.action == "report_race_result"))
    ).scalars().first()
    assert row is not None
    assert secret_name not in str(row.new_value)
    assert set(row.new_value.keys()) == {"event", "is_new_race", "has_medal"}


# ── Edit race + result ───────────────────────────────────────────────────────

async def test_update_race_name_date_location(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    race_id = created.json()["data"]["id"]
    res = await async_client.patch(
        f"{API}/athletes/{athlete.id}/races/{race_id}", headers=headers,
        json={"location": "Bandung"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["location"] == "Bandung"


async def test_update_race_to_existing_name_date_is_409(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    race_a = (await _report(async_client, headers, athlete.id, **_sprint(name="Race A", race_date="2026-01-01"))).json()["data"]
    race_b = (await _report(async_client, headers, athlete.id, **_sprint(name="Race B", race_date="2026-02-01"))).json()["data"]
    res = await async_client.patch(
        f"{API}/athletes/{athlete.id}/races/{race_b['id']}", headers=headers,
        json={"name": "Race A", "date": "2026-01-01"},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "RACE_EXISTS"
    assert race_a  # keep lint happy / documents intent


# ── Time formatting: ONE formatter, m:ss,d at/above 60 s ────────────────────

@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (24.6, "24,6 dtk"),
        (64.2, "1:04,2"),
        (59.95, "1:00,0"),
        (112.3, "1:52,3"),
    ],
)
async def test_result_label_time_formatting(async_client, test_db, create_test_user, auth_headers, seconds, expected):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _report(async_client, headers, athlete.id, **_sprint(seconds=seconds))
    assert res.status_code == 201, res.text
    assert res.json()["data"]["results"][0]["result_label"] == expected


async def test_update_result_fields(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    race = created.json()["data"]
    result_id = race["results"][0]["id"]
    res = await async_client.patch(
        f"{API}/athletes/{athlete.id}/races/{race['id']}/results/{result_id}", headers=headers,
        json={"rank": 1, "field_size": 10, "medal": "emas"},
    )
    assert res.status_code == 200, res.text
    out = res.json()["data"]["results"][0]
    assert out["rank_label"] == "1 dari 10"
    assert out["medal"] == "emas"


# ── Sabotage: each of these breaks one rule on purpose, proves the test
# above would have caught it, then is reverted (contract §Tests, §Rules).

async def test_sabotage_skip_ownership_check_would_be_caught(async_client, test_db, create_test_user, auth_headers, monkeypatch):
    """If `_own_race` stopped checking race.athlete_id == athlete.id, a
    sibling's (or another family's) race would be readable/editable through
    the wrong athlete url. test_sibling_race_is_404_via_wrong_athlete_url
    and test_ownership_404_on_every_endpoint are where that regresses.
    """
    from app.api.v1.family import service

    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    _, other_athlete, other_headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await _report(async_client, other_headers, other_athlete.id, **_sprint())
    race_id = created.json()["data"]["id"]

    orig = service._own_race_for_update

    async def _broken_own_race(db, user, athlete_id, race_id_):
        athlete_row = await service._own_athlete_for_update(db, user, athlete_id)
        race = await db.get(service.AthleteRace, race_id_)
        if race is None:
            raise service._race_not_found()
        return athlete_row, race  # BUG: no race.athlete_id == athlete_row.id check

    monkeypatch.setattr(service, "_own_race_for_update", _broken_own_race)
    csrf = uuid.uuid4().hex
    async_client.cookies.set("csrf_token", csrf)
    headers["X-CSRF-Token"] = csrf
    res = await async_client.patch(f"{API}/athletes/{athlete.id}/races/{race_id}", headers=headers, json={"location": "x"})
    assert res.status_code == 200, "sabotage should have let a foreign race through — if this 404s, the bug was fixed elsewhere"

    monkeypatch.setattr(service, "_own_race_for_update", orig)
    res = await async_client.patch(f"{API}/athletes/{athlete.id}/races/{race_id}", headers=headers, json={"location": "x"})
    assert res.status_code == 404 and res.json()["error"]["code"] == "RACE_NOT_FOUND"


async def test_sabotage_pb_on_first_result_would_be_caught(async_client, test_db, create_test_user, auth_headers, monkeypatch):
    """If `_pb_new_map` treated an event's first-ever result as PB BARU
    (dropping the `best is not None` guard), test_pb_baru_not_on_first_result_and_not_on_tie
    is where that regresses.
    """
    from app.api.v1.family import service

    orig = service._pb_new_map

    async def _broken_pb_new_map(db, athlete_id):
        rows = (
            await db.execute(
                select(AthleteRaceResult)
                .join(AthleteRace, AthleteRace.id == AthleteRaceResult.race_id)
                .where(AthleteRace.athlete_id == athlete_id, AthleteRaceResult.event.in_(("sprint_200", "m500", "m1000")))
                .order_by(AthleteRace.race_date, AthleteRaceResult.created_at)
            )
        ).scalars().all()
        pb_map = {}
        best_by_event = {}
        for result in rows:
            best = best_by_event.get(result.event)
            pb_map[result.id] = True  # BUG: always PB, even the very first result
            if best is None or result.time_ms < best:
                best_by_event[result.event] = result.time_ms
        return pb_map

    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)

    monkeypatch.setattr(service, "_pb_new_map", _broken_pb_new_map)
    created = await _report(async_client, headers, athlete.id, **_sprint())
    assert created.json()["data"]["results"][0]["is_pb_new"] is True, "sabotage should have marked the first result PB BARU"

    monkeypatch.setattr(service, "_pb_new_map", orig)
    second = await _report(async_client, headers, athlete.id, **_sprint(name="Lomba lain", race_date="2026-01-01"))
    assert second.json()["data"]["results"][0]["is_pb_new"] is False


async def test_sabotage_counting_medals_with_no_medal_would_be_caught(
    async_client, test_db, create_test_user, auth_headers, monkeypatch,
):
    """If medal counting dropped the `if r.medal:` guard and counted every
    result regardless of medal, test_medal_counts_and_pb is where that
    regresses — four results, only three medalled.
    """
    from app.api.v1.family import service

    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    await _report(async_client, headers, athlete.id, **_sprint(name="A", race_date="2025-03-16", seconds=28.1, medal=None))
    await _report(async_client, headers, athlete.id, **_sprint(name="B", race_date="2025-11-23", seconds=26.4, medal="perak"))

    orig = service.get_races

    async def _broken_get_races(db, user, athlete_id):
        page = await orig(db, user, athlete_id)
        # BUG: count every result as a medal, not just the medalled ones.
        total_results = sum(len(r.results) for r in page.races)
        page.stats.medals.perak = total_results
        return page

    monkeypatch.setattr(service, "get_races", _broken_get_races)
    res = await async_client.get(f"{API}/athletes/{athlete.id}/races", headers=headers)
    assert res.json()["data"]["stats"]["medals"]["perak"] == 2, "sabotage should have over-counted medals"

    monkeypatch.setattr(service, "get_races", orig)
    res = await async_client.get(f"{API}/athletes/{athlete.id}/races", headers=headers)
    assert res.json()["data"]["stats"]["medals"] == {"emas": 0, "perak": 1, "perunggu": 0}


async def test_sabotage_remove_name_length_check_would_be_caught(
    async_client, test_db, create_test_user, auth_headers, monkeypatch,
):
    """If `_check_name_length` were a no-op, a 300-char name would reach the
    psycopg insert and the service's own 422 contract would be gone — either
    a raw 500 (StringDataRightTruncation) or (on SQLite, no column limit) a
    silently-stored over-length name. test_race_name_too_long_on_create is
    where either of those regresses.
    """
    from app.api.v1.family import service

    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)

    orig = service._check_name_length
    monkeypatch.setattr(service, "_check_name_length", lambda name: None)
    res = await _report(async_client, headers, athlete.id, **_sprint(name="A" * 300))
    assert res.status_code != 422 or res.json()["error"]["code"] != "RACE_NAME_TOO_LONG", (
        "sabotage should have let a 300-char name through RACE_NAME_TOO_LONG"
    )

    monkeypatch.setattr(service, "_check_name_length", orig)
    res = await _report(async_client, headers, athlete.id, **_sprint(name="B" * 300, race_date="2026-02-02"))
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RACE_NAME_TOO_LONG"
