"""Self-service registration (design v4 board 09, docs/alur-pendaftaran.md)."""
import uuid
from datetime import date, time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select

from app.api.v1.registration.service import age_category, age_on, club_today
from app.core.config import settings
from app.core.seed import seed_permissions, seed_role_permissions, seed_roles
from app.models.audit import AuditLog
from app.models.family import AthleteContact
from app.models.rbac import Role, UserRole
from app.models.registration import Athlete, RegistrantProfile, RegistrationConsent
from app.models.training import Program, ProgramSlot, Venue
from app.models.user import EmailVerification, User

API = "/api/v1/registration"
PW = "Rahasia#2026"
MAIL = "app.api.v1.auth.email"


@pytest.fixture(autouse=True)
def _open(monkeypatch):
    monkeypatch.setattr(settings, "REGISTRATION_OPEN", True)


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("reg-%@example.com"))))]
    athletes = [a for a, in (await test_db.execute(select(Athlete.id).where(Athlete.account_id.in_(users))))]
    await test_db.execute(delete(AthleteContact).where(AthleteContact.athlete_id.in_(athletes)))
    await test_db.execute(delete(Athlete).where(Athlete.account_id.in_(users)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(UserRole).where(UserRole.user_id.in_(users)))
    await test_db.execute(delete(EmailVerification).where(EmailVerification.user_id.in_(users)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    from app.models.token import LoginAttempt, RefreshToken

    await test_db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(users)))
    await test_db.execute(delete(LoginAttempt).where(LoginAttempt.email.like("reg-%@example.com")))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("Reg prog %"))))]
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.program_id.in_(progs)))
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(Venue).where(Venue.name.like("Reg venue %")))
    await test_db.commit()


def _email():
    return f"reg-{uuid.uuid4().hex[:8]}@example.com"


async def _program(test_db, active=True, slots=True) -> str:
    venue = Venue(id=uuid.uuid4(), name=f"Reg venue {uuid.uuid4().hex[:6]}")
    prog = Program(id=uuid.uuid4(), name=f"Reg prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=active)
    test_db.add_all([venue, prog])
    await test_db.flush()
    if slots:
        test_db.add_all([
            ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=6, start_time=time(10), end_time=time(14),
                        venue_id=venue.id),
            ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=5, start_time=time(10), end_time=time(14),
                        venue_id=venue.id),
        ])
    await test_db.commit()
    return str(prog.id)


def _birth(years: int, days_after: int = 0) -> str:
    t = club_today()
    try:
        d = t.replace(year=t.year - years)
    except ValueError:  # 29 Feb
        d = t.replace(year=t.year - years, day=28)
    return date.fromordinal(d.toordinal() + days_after).isoformat()


def _kid(program_id: str, **kw) -> dict:
    body = {
        "name": "Raka Pratama", "birth_date": _birth(10), "sex": "L", "experience": "none", "gear": "advice",
        "allergy": "Kacang", "emergency_same_as_account": True, "program_id": program_id,
    }
    body.update(kw)
    return body


async def _account(async_client, test_db, kind="parent", **kw):
    await seed_roles(test_db)
    body = {"kind": kind, "name": "Sari Wulandari", "email": _email(), "password": PW,
            "phone": "+62 812-3456-7890", "relation": "Ibu" if kind == "parent" else None}
    body.update(kw)
    with patch(f"{MAIL}.send_verification_email", new=AsyncMock()) as sent:
        res = await async_client.post(f"{API}/account", json=body)
    return res, body, sent


def _h(res) -> dict:
    """Bearer plus the CSRF header matching the cookie this account was given."""
    return {
        "Authorization": f"Bearer {res.json()['data']['access_token']}",
        "X-CSRF-Token": res.cookies.get("csrf_token", ""),
    }


async def _verify(test_db, email):
    test_db.expire_all()
    user = (await test_db.execute(select(User).where(User.email == email))).scalar_one()
    user.is_verified = True
    await test_db.commit()


# ── Pure helpers ────────────────────────────────────────────────────────────

def test_age_and_category():
    assert age_on(date(2016, 5, 2), date(2026, 5, 1)) == 9
    assert age_on(date(2016, 5, 2), date(2026, 5, 2)) == 10
    assert [age_category(a) for a in (4, 6, 7, 9, 10, 12, 13, 17, 18)] == [
        "Usia dini", "Usia dini", "Anak", "Anak", "Pra-remaja", "Pra-remaja", "Remaja", "Remaja", "Dewasa",
    ]


# ── Open / closed ───────────────────────────────────────────────────────────

async def test_closed_registration_refuses_new_accounts_and_athletes(async_client, test_db, monkeypatch):
    monkeypatch.setattr(settings, "REGISTRATION_OPEN", False)
    res, _, _ = await _account(async_client, test_db)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "REGISTRATION_CLOSED"
    assert (await async_client.get(f"{API}/programs")).status_code == 403


# ── Account ─────────────────────────────────────────────────────────────────

async def test_a_parent_account_is_created_signed_in_and_sent_a_verification_link(async_client, test_db):
    res, body, sent = await _account(async_client, test_db)
    assert res.status_code == 201, res.text
    assert "refresh_token" in res.cookies and "csrf_token" in res.cookies
    sent.assert_awaited_once()
    assert sent.await_args.args[0] == body["email"]

    test_db.expire_all()
    user = (await test_db.execute(select(User).where(User.email == body["email"]))).scalar_one()
    assert (user.status, user.is_verified) == ("active", False)
    profile = await test_db.get(RegistrantProfile, user.id)
    assert (profile.kind, profile.phone, profile.relation) == ("parent", "081234567890", "Ibu")
    roles = (await test_db.execute(
        select(Role.slug).join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == user.id)
    )).scalars().all()
    assert roles == ["parent"]
    assert (await test_db.execute(
        select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.module == "registration")
    )).scalars().first() is not None

    me = await async_client.get(f"{API}/me", headers=_h(res))
    assert me.status_code == 200
    d = me.json()["data"]
    assert (d["kind"], d["email_verified"], d["athletes"]) == ("parent", False, [])


async def test_an_adult_account_gets_the_athlete_role_and_no_relation(async_client, test_db):
    res, body, _ = await _account(async_client, test_db, kind="self", relation="Ayah")
    assert res.status_code == 201, res.text
    test_db.expire_all()
    user = (await test_db.execute(select(User).where(User.email == body["email"]))).scalar_one()
    assert (await test_db.get(RegistrantProfile, user.id)).relation is None
    slug = (await test_db.execute(
        select(Role.slug).join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == user.id)
    )).scalar_one()
    assert slug == "athlete"


async def test_an_address_already_in_use_is_refused_whatever_its_case(async_client, test_db):
    res, body, _ = await _account(async_client, test_db)
    assert res.status_code == 201
    again, _, _ = await _account(async_client, test_db, email=body["email"].upper())
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "AUTH_EMAIL_ALREADY_EXISTS"


@pytest.mark.parametrize("change", [
    {"relation": None},           # a parent says who they are to the child
    {"phone": "12345"},           # not a mobile number
    {"phone": "0712345678"},
    {"password": "lemah"},        # the app's password rules
    {"name": "Al"},
])
async def test_account_fields_are_checked(async_client, test_db, change):
    res, _, sent = await _account(async_client, test_db, **change)
    assert res.status_code == 422, res.text
    sent.assert_not_awaited()


async def test_the_account_exists_even_when_the_verification_mail_fails(async_client, test_db):
    await seed_roles(test_db)
    body = {"kind": "parent", "name": "Sari W", "email": _email(), "password": PW, "phone": "081234567890",
            "relation": "Ayah"}
    with patch(f"{MAIL}.send_verification_email", new=AsyncMock(side_effect=OSError("smtp down"))):
        res = await async_client.post(f"{API}/account", json=body)
    assert res.status_code == 201


async def test_someone_without_a_registration_has_nothing_here(async_client, create_test_user, auth_headers):
    user = await create_test_user(email=_email())
    res = await async_client.get(f"{API}/me", headers=auth_headers(user))
    assert res.status_code == 404


async def test_registrants_do_not_see_club_figures(async_client, test_db):
    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)
    res, _, _ = await _account(async_client, test_db)
    stats = await async_client.get("/api/v1/dashboard/stats", headers=_h(res))
    assert stats.status_code == 403


async def test_the_account_can_correct_its_details(async_client, test_db):
    res, _, _ = await _account(async_client, test_db)
    up = await async_client.patch(f"{API}/me", headers=_h(res),
                                  json={"name": "Sari Wulan", "phone": "0811 1111 1111", "relation": "Wali"})
    assert up.status_code == 200, up.text
    d = up.json()["data"]
    assert (d["name"], d["phone"], d["relation"]) == ("Sari Wulan", "081111111111", "Wali")


# ── Programs ────────────────────────────────────────────────────────────────

async def test_programs_list_active_ones_with_their_weekly_times(async_client, test_db):
    on = await _program(test_db)
    off = await _program(test_db, active=False)
    res = await async_client.get(f"{API}/programs")
    assert res.status_code == 200
    rows = {r["id"]: r for r in res.json()["data"]}
    assert off not in rows
    assert rows[on]["schedule"].startswith("Sabtu & Minggu · 10.00–14.00 · Reg venue ")


# ── Athletes ────────────────────────────────────────────────────────────────

async def test_a_parent_saves_several_children_with_age_and_category(async_client, test_db):
    prog = await _program(test_db)
    res, _, _ = await _account(async_client, test_db)
    h = _h(res)
    a = await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))
    assert a.status_code == 201, a.text
    d = a.json()["data"]
    assert (d["age"], d["age_category"], d["status"], d["reg_no"], d["is_self"]) == (10, "Pra-remaja", "draft", None, False)
    b = await async_client.post(f"{API}/athletes", headers=h, json=_kid(
        prog, name="Nadia Putri", birth_date=_birth(13), sex="P", experience="club", previous_club="Klub Lama",
        emergency_same_as_account=False, emergency_name="Budi", emergency_phone="0813-0000-0000"))
    assert b.status_code == 201, b.text
    assert b.json()["data"]["emergency_phone"] == "081300000000"
    me = (await async_client.get(f"{API}/me", headers=h)).json()["data"]
    assert [x["name"] for x in me["athletes"]] == ["Raka Pratama", "Nadia Putri"]


@pytest.mark.parametrize(("change", "status"), [
    ({"birth_date": _birth(4, days_after=1)}, 422),       # one day short of 4
    ({"birth_date": _birth(71)}, 422),
    ({"experience": "club"}, 422),                         # which club?
    ({"emergency_same_as_account": False}, 422),           # then who?
    ({"name": "  "}, 422),
])
async def test_child_fields_are_checked(async_client, test_db, change, status):
    prog = await _program(test_db)
    res, _, _ = await _account(async_client, test_db)
    a = await async_client.post(f"{API}/athletes", headers=_h(res), json=_kid(prog, **change))
    assert a.status_code == status, a.text


async def test_exactly_four_years_old_is_allowed(async_client, test_db):
    prog = await _program(test_db)
    res, _, _ = await _account(async_client, test_db)
    a = await async_client.post(f"{API}/athletes", headers=_h(res), json=_kid(prog, birth_date=_birth(4)))
    assert a.status_code == 201, a.text


async def test_a_switched_off_program_cannot_be_chosen(async_client, test_db):
    prog = await _program(test_db, active=False)
    res, _, _ = await _account(async_client, test_db)
    a = await async_client.post(f"{API}/athletes", headers=_h(res), json=_kid(prog))
    assert a.status_code == 422
    assert a.json()["error"]["code"] == "REGISTRATION_PROGRAM_INVALID"


async def test_an_adult_registers_once_themself_with_someone_else_to_call(async_client, test_db):
    prog = await _program(test_db)
    res, _, _ = await _account(async_client, test_db, kind="self")
    h = _h(res)
    young = await async_client.post(f"{API}/athletes", headers=h, json=_kid(
        prog, birth_date=_birth(17), emergency_same_as_account=False, emergency_name="Ibu", emergency_phone="0812000000"))
    assert young.json()["error"]["code"] == "REGISTRATION_NOT_ADULT"
    no_contact = await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog, birth_date=_birth(25)))
    assert no_contact.json()["error"]["code"] == "REGISTRATION_EMERGENCY_REQUIRED"
    ok = await async_client.post(f"{API}/athletes", headers=h, json=_kid(
        prog, birth_date=_birth(25), emergency_same_as_account=False, emergency_name="Ibu", emergency_phone="0812000000"))
    assert ok.status_code == 201, ok.text
    assert ok.json()["data"]["is_self"] is True
    second = await async_client.post(f"{API}/athletes", headers=h, json=_kid(
        prog, birth_date=_birth(30), emergency_same_as_account=False, emergency_name="Ibu", emergency_phone="0812000000"))
    assert second.json()["error"]["code"] == "REGISTRATION_SELF_ONLY"


async def test_one_account_cannot_touch_another_accounts_children(async_client, test_db):
    prog = await _program(test_db)
    owner, _, _ = await _account(async_client, test_db)
    kid = (await async_client.post(f"{API}/athletes", headers=_h(owner), json=_kid(prog))).json()["data"]["id"]
    other, _, _ = await _account(async_client, test_db)
    h = _h(other)
    assert (await async_client.put(f"{API}/athletes/{kid}", headers=h, json=_kid(prog, name="Diubah"))).status_code == 404
    assert (await async_client.delete(f"{API}/athletes/{kid}", headers=h)).status_code == 404
    assert (await async_client.get(f"{API}/me", headers=h)).json()["data"]["athletes"] == []


async def test_a_draft_can_be_changed_and_removed(async_client, test_db):
    prog = await _program(test_db)
    res, _, _ = await _account(async_client, test_db)
    h = _h(res)
    kid = (await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))).json()["data"]["id"]
    up = await async_client.put(f"{API}/athletes/{kid}", headers=h, json=_kid(prog, name="Raka P", gear="complete"))
    assert (up.json()["data"]["name"], up.json()["data"]["gear"]) == ("Raka P", "complete")
    assert (await async_client.delete(f"{API}/athletes/{kid}", headers=h)).status_code == 200
    assert (await async_client.get(f"{API}/me", headers=h)).json()["data"]["athletes"] == []


# ── Sending ─────────────────────────────────────────────────────────────────

CONSENT = {"rules": True, "risk": True, "data": True, "media": False}


async def test_sending_needs_a_verified_email(async_client, test_db):
    prog = await _program(test_db)
    res, _, _ = await _account(async_client, test_db)
    h = _h(res)
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))
    sent = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
    assert sent.status_code == 403
    assert sent.json()["error"]["code"] == "REGISTRATION_EMAIL_UNVERIFIED"


@pytest.mark.parametrize("missing", ["rules", "risk", "data"])
async def test_each_required_consent_is_required(async_client, test_db, missing):
    prog = await _program(test_db)
    res, body, _ = await _account(async_client, test_db)
    h = _h(res)
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))
    await _verify(test_db, body["email"])
    sent = await async_client.post(f"{API}/submit", headers=h, json={**CONSENT, missing: False})
    assert sent.status_code == 422
    assert sent.json()["error"]["code"] == "REGISTRATION_CONSENT_REQUIRED"


async def test_nothing_to_send(async_client, test_db):
    res, body, _ = await _account(async_client, test_db)
    await _verify(test_db, body["email"])
    sent = await async_client.post(f"{API}/submit", headers=_h(res), json=CONSENT)
    assert sent.json()["error"]["code"] == "REGISTRATION_NOTHING_TO_SEND"


async def test_sending_numbers_every_child_records_consents_and_mails_a_confirmation(async_client, test_db):
    prog = await _program(test_db)
    res, body, _ = await _account(async_client, test_db)
    h = _h(res)
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog, name="Nadia Putri", sex="P"))
    await _verify(test_db, body["email"])
    with patch(f"{MAIL}.send_registration_received_email", new=AsyncMock()) as mail:
        sent = await async_client.post(f"{API}/submit", headers=h, json={**CONSENT, "media": True})
    assert sent.status_code == 200, sent.text
    kids = sent.json()["data"]["athletes"]
    prefix = f"REG-{club_today():%y%m}-"
    numbers = [k["reg_no"] for k in kids]
    assert all(n.startswith(prefix) for n in numbers)
    assert int(numbers[1][-4:]) == int(numbers[0][-4:]) + 1
    assert {k["status"] for k in kids} == {"pending"}
    assert all(k["media_consent"] for k in kids)
    mail.assert_awaited_once()
    assert mail.await_args.args == (body["email"], [("Raka Pratama", numbers[0]), ("Nadia Putri", numbers[1])])

    test_db.expire_all()
    rows = (await test_db.execute(
        select(RegistrationConsent).join(Athlete).where(Athlete.reg_no.in_(numbers))
    )).scalars().all()
    assert len(rows) == 8
    assert {(r.kind, r.granted) for r in rows} == {("rules", True), ("risk", True), ("data", True), ("media", True)}
    assert {r.terms_version for r in rows} == {settings.REGISTRATION_TERMS_VERSION}

    # Sent means fixed: the account can no longer change or withdraw it here.
    kid = kids[0]["id"]
    assert (await async_client.put(f"{API}/athletes/{kid}", headers=h, json=_kid(prog))).status_code == 409
    assert (await async_client.delete(f"{API}/athletes/{kid}", headers=h)).status_code == 409
    again = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
    assert again.json()["error"]["code"] == "REGISTRATION_NOTHING_TO_SEND"


async def test_submitting_creates_an_emergency_contact_when_not_the_account_holder(async_client, test_db):
    prog = await _program(test_db)
    res, body, _ = await _account(async_client, test_db)
    h = _h(res)
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(
        prog, emergency_same_as_account=False, emergency_name="Nenek Ani", emergency_phone="081200000099",
    ))
    await _verify(test_db, body["email"])
    with patch(f"{MAIL}.send_registration_received_email", new=AsyncMock()):
        sent = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
    assert sent.status_code == 200, sent.text
    kid_id = uuid.UUID(sent.json()["data"]["athletes"][0]["id"])

    test_db.expire_all()
    contact = (
        await test_db.execute(select(AthleteContact).where(AthleteContact.athlete_id == kid_id))
    ).scalar_one()
    assert (contact.name, contact.phone, contact.relation, contact.emergency_order, contact.can_pickup) == (
        "Nenek Ani", "081200000099", "Kontak darurat", 1, False,
    )

    # Idempotent: a second submit attempt (nothing left to send) does not duplicate it.
    again = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
    assert again.json()["error"]["code"] == "REGISTRATION_NOTHING_TO_SEND"
    count = (
        await test_db.execute(select(AthleteContact.id).where(AthleteContact.athlete_id == kid_id))
    ).all()
    assert len(count) == 1


async def test_submitting_creates_no_contact_when_the_account_holder_is_the_emergency_contact(
    async_client, test_db,
):
    prog = await _program(test_db)
    res, body, _ = await _account(async_client, test_db)
    h = _h(res)
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog, emergency_same_as_account=True))
    await _verify(test_db, body["email"])
    with patch(f"{MAIL}.send_registration_received_email", new=AsyncMock()):
        sent = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
    assert sent.status_code == 200, sent.text
    kid_id = uuid.UUID(sent.json()["data"]["athletes"][0]["id"])

    test_db.expire_all()
    count = (
        await test_db.execute(select(AthleteContact.id).where(AthleteContact.athlete_id == kid_id))
    ).all()
    assert count == []


async def test_numbers_keep_counting_across_accounts(async_client, test_db):
    prog = await _program(test_db)
    numbers = []
    for _ in range(2):
        res, body, _ = await _account(async_client, test_db)
        h = _h(res)
        await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))
        await _verify(test_db, body["email"])
        with patch(f"{MAIL}.send_registration_received_email", new=AsyncMock()):
            sent = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
        numbers.append(sent.json()["data"]["athletes"][0]["reg_no"])
    assert int(numbers[1][-4:]) == int(numbers[0][-4:]) + 1


async def test_a_failed_confirmation_mail_does_not_undo_the_registration(async_client, test_db):
    prog = await _program(test_db)
    res, body, _ = await _account(async_client, test_db)
    h = _h(res)
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))
    await _verify(test_db, body["email"])
    with patch(f"{MAIL}.send_registration_received_email", new=AsyncMock(side_effect=OSError("smtp down"))):
        sent = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
    assert sent.status_code == 200
    kid = sent.json()["data"]["athletes"][0]
    assert kid["status"] == "pending"
    # No photo/video permission given: the athlete is not publishable.
    assert kid["media_consent"] is False


# ── Review follow-ups ───────────────────────────────────────────────────────

async def test_the_parent_path_is_for_children_under_eighteen(async_client, test_db):
    prog = await _program(test_db)
    res, _, _ = await _account(async_client, test_db)
    h = _h(res)
    adult = await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog, birth_date=_birth(18)))
    assert adult.status_code == 422
    assert adult.json()["error"]["code"] == "REGISTRATION_ADULT_SELF"
    almost = await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog, birth_date=_birth(18, days_after=1)))
    assert almost.status_code == 201, almost.text


async def test_drafts_can_be_tidied_while_registration_is_closed(async_client, test_db, monkeypatch):
    prog = await _program(test_db)
    res, body, _ = await _account(async_client, test_db)
    h = _h(res)
    keep = (await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))).json()["data"]["id"]
    drop = (await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog, name="Nadia"))).json()["data"]["id"]
    await _verify(test_db, body["email"])
    monkeypatch.setattr(settings, "REGISTRATION_OPEN", False)
    assert (await async_client.put(f"{API}/athletes/{keep}", headers=h, json=_kid(prog, name="Raka P"))).status_code == 200
    assert (await async_client.delete(f"{API}/athletes/{drop}", headers=h)).status_code == 200
    # ...but nothing new comes in and nothing is sent.
    assert (await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))).status_code == 403
    assert (await async_client.post(f"{API}/submit", headers=h, json=CONSENT)).status_code == 403


async def test_a_switched_off_registrant_role_stops_new_accounts(async_client, test_db):
    await seed_roles(test_db)
    role = (await test_db.execute(select(Role).where(Role.slug == "parent"))).scalar_one()
    role.is_active = False
    await test_db.commit()
    try:
        res, body, sent = await _account(async_client, test_db)
        assert res.status_code == 503
        assert res.json()["error"]["code"] == "REGISTRATION_UNAVAILABLE"
        sent.assert_not_awaited()
        assert (await test_db.execute(select(User).where(User.email == body["email"]))).first() is None
    finally:
        await test_db.rollback()
        role = (await test_db.execute(select(Role).where(Role.slug == "parent"))).scalar_one()
        role.is_active = True
        await test_db.commit()


async def test_a_lost_audit_entry_does_not_fail_the_new_account(async_client, test_db):
    from sqlalchemy import text

    async def fails_mid_transaction(db, **_kw):
        # Like a real failure: the audit row's transaction has begun, so the
        # rollback that follows expires every loaded object, the user included.
        await db.execute(text("select 1"))
        raise RuntimeError("audit down")

    with patch("app.core.audit.log_action", new=fails_mid_transaction):
        res, body, _ = await _account(async_client, test_db)
    assert res.status_code == 201, res.text
    assert res.json()["data"]["user"]["email"] == body["email"]


async def test_writes_need_the_csrf_header(async_client, test_db):
    prog = await _program(test_db)
    res, _, _ = await _account(async_client, test_db)
    bearer = {"Authorization": _h(res)["Authorization"]}
    for method, url, payload in (
        ("PATCH", f"{API}/me", {"name": "Sari X"}),
        ("POST", f"{API}/athletes", _kid(prog)),
        ("POST", f"{API}/submit", CONSENT),
    ):
        missing = await async_client.request(method, url, headers=bearer, json=payload)
        assert missing.status_code == 403
        assert missing.json()["error"]["code"] == "CSRF_TOKEN_INVALID"
        wrong = await async_client.request(method, url, headers={**bearer, "X-CSRF-Token": "x"}, json=payload)
        assert wrong.json()["error"]["code"] == "CSRF_TOKEN_INVALID"


async def test_numbering_reads_numbers_and_skips_hand_typed_ones(async_client, test_db):
    prog = await _program(test_db)
    prefix = f"REG-{club_today():%y%m}-"
    old, _, _ = await _account(async_client, test_db)
    h = _h(old)
    ids = [(await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog, name=n))).json()["data"]["id"]
           for n in ("Lama Satu", "Lama Dua")]
    for athlete_id, number in zip(ids, (f"{prefix}12345", f"{prefix}ketik-manual"), strict=True):
        a = await test_db.get(Athlete, uuid.UUID(athlete_id))
        a.reg_no, a.status = number, "pending"
    await test_db.commit()

    res, body, _ = await _account(async_client, test_db)
    h = _h(res)
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))
    await _verify(test_db, body["email"])
    with patch(f"{MAIL}.send_registration_received_email", new=AsyncMock()):
        sent = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
    assert sent.status_code == 200, sent.text
    assert sent.json()["data"]["athletes"][0]["reg_no"] == f"{prefix}12346"


async def test_a_lost_audit_entry_does_not_fail_sending(async_client, test_db):
    from sqlalchemy import text

    async def fails_mid_transaction(db, **_kw):
        await db.execute(text("select 1"))
        raise RuntimeError("audit down")

    prog = await _program(test_db)
    res, body, _ = await _account(async_client, test_db)
    h = _h(res)
    await async_client.post(f"{API}/athletes", headers=h, json=_kid(prog))
    await _verify(test_db, body["email"])
    with patch("app.core.audit.log_action", new=fails_mid_transaction), \
            patch(f"{MAIL}.send_registration_received_email", new=AsyncMock()) as mail:
        sent = await async_client.post(f"{API}/submit", headers=h, json=CONSENT)
    assert sent.status_code == 200, sent.text
    assert mail.await_args.args[0] == body["email"]

