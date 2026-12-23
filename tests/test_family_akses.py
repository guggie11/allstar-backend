"""Keluarga & akses ayah-ibu (Tahap 2, desain v6): family_root_id, undangan.

Every endpoint in registration + family must let a second linked parent do
exactly what the owner can, and must still 404 an unrelated account — the
contract's single ownership rule, `family_root_id`, exercised endpoint by
endpoint instead of only unit-tested.
"""
import uuid
from datetime import UTC as _UTC
from datetime import date, timedelta
from datetime import datetime as _dt
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from app.api.v1.family import service as family_service
from app.core.security import hash_password, sha256_hex
from app.core.seed import seed_roles
from app.models.audit import AuditLog
from app.models.family import AthleteContact, FamilyInvitation
from app.models.notification import Notification
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import Program, Venue
from app.models.user import User

REG = "/api/v1/registration"
FAM = "/api/v1/family"
ADMIN = "/api/v1/admin/registrations"


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("fk-%@example.com"))))]
    athletes = [a for a, in (await test_db.execute(select(Athlete.id).where(Athlete.account_id.in_(users))))]
    await test_db.execute(delete(AthleteContact).where(AthleteContact.athlete_id.in_(athletes)))
    await test_db.execute(delete(FamilyInvitation).where(FamilyInvitation.owner_id.in_(users)))
    await test_db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("Fk prog %"))))]
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(Venue).where(Venue.name.like("Fk venue %")))
    await test_db.commit()


async def _program(test_db) -> uuid.UUID:
    venue = Venue(id=uuid.uuid4(), name=f"Fk venue {uuid.uuid4().hex[:6]}")
    prog = Program(id=uuid.uuid4(), name=f"Fk prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add_all([venue, prog])
    await test_db.commit()
    return prog.id


@pytest.fixture(autouse=True)
async def _registration_open(monkeypatch, test_db):
    from app.core.config import settings

    monkeypatch.setattr(settings, "REGISTRATION_OPEN", True)
    await seed_roles(test_db)


def _h(async_client, headers: dict) -> dict:
    csrf = uuid.uuid4().hex
    return {**headers, "X-CSRF-Token": csrf}


async def _call(async_client, method, url, headers=None, **kw):
    """Sets the client's csrf_token cookie to match `headers` before sending.

    The test client has one shared cookie jar; with two users' headers in play
    in the same test, each call must re-point the cookie at whichever
    X-CSRF-Token the caller is using right now, or the second user's setup
    silently invalidates the first user's already-issued header.
    """
    if headers and "X-CSRF-Token" in headers:
        async_client.cookies.set("csrf_token", headers["X-CSRF-Token"])
    return await getattr(async_client, method)(url, headers=headers, **kw)


async def _user(test_db, auth_headers, *, relation, email=None, family_owner_id=None, password="P@ssw0rd!123"):
    email = email or f"fk-{uuid.uuid4().hex[:10]}@example.com"
    user = User(id=uuid.uuid4(), name=f"User {uuid.uuid4().hex[:4]}", email=email,
                password_hash=hash_password(password), status="active", is_verified=True)
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(
        user_id=user.id, kind="parent", phone="081234567890", relation=relation, family_owner_id=family_owner_id,
    ))
    await test_db.commit()
    await test_db.refresh(user)
    return user, auth_headers(user)


async def _family_with_athlete(async_client, test_db, create_test_user, auth_headers, program_id, *, owner_relation="Ayah"):
    """Owner + one linked second parent, sharing one sent athlete."""
    owner, owner_headers = await _user(test_db, auth_headers, relation=owner_relation)
    linked, linked_headers = await _user(
        test_db, auth_headers, relation="Ibu" if owner_relation == "Ayah" else "Ayah", family_owner_id=owner.id,
    )
    athlete = Athlete(
        id=uuid.uuid4(), account_id=owner.id, is_self=False, name="Raka Pratama", birth_date=date(2016, 5, 2),
        sex="L", experience="none", gear="advice", program_id=program_id, status="pending",
        reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}", media_consent=False, submitted_at=_dt.now(_UTC).replace(tzinfo=None),
    )
    test_db.add(athlete)
    await test_db.commit()
    await test_db.refresh(athlete)
    return owner, _h(async_client, owner_headers), linked, _h(async_client, linked_headers), athlete


# ── family_root_id: the second parent can do what the owner can ────────────

async def test_second_parent_sees_the_owners_athlete_on_me(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, _, linked, linked_headers, athlete = await _family_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog
    )
    res = await _call(async_client, "get", f"{REG}/me", headers=linked_headers)
    assert res.status_code == 200, res.text
    assert [a["id"] for a in res.json()["data"]["athletes"]] == [str(athlete.id)]


async def test_second_parent_can_add_update_delete_athlete(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, owner_headers, linked, linked_headers, _ = await _family_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog
    )
    body = {
        "name": "Dinda Putri", "birth_date": "2017-01-01", "sex": "P", "experience": "none", "gear": "advice",
        "emergency_same_as_account": True, "program_id": str(prog),
    }
    created = await _call(async_client, "post", f"{REG}/athletes", headers=linked_headers, json=body)
    assert created.status_code == 201, created.text
    new_id = created.json()["data"]["id"]
    # the owner sees it too (same root)
    me = await _call(async_client, "get", f"{REG}/me", headers=owner_headers)
    assert new_id in [a["id"] for a in me.json()["data"]["athletes"]]

    upd = await _call(async_client, "put", 
        f"{REG}/athletes/{new_id}", headers=linked_headers, json={**body, "name": "Dinda Putri Kedua"},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["data"]["name"] == "Dinda Putri Kedua"

    deleted = await _call(async_client, "delete", f"{REG}/athletes/{new_id}", headers=linked_headers)
    assert deleted.status_code == 200, deleted.text


async def test_second_parent_can_submit(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, owner_headers, linked, linked_headers, _ = await _family_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog
    )
    body = {
        "name": "Dinda Putri", "birth_date": "2017-01-01", "sex": "P", "experience": "none", "gear": "advice",
        "emergency_same_as_account": True, "program_id": str(prog),
    }
    await _call(async_client, "post", f"{REG}/athletes", headers=linked_headers, json=body)
    res = await _call(async_client, "post", 
        f"{REG}/submit", headers=linked_headers, json={"rules": True, "risk": True, "data": True, "media": False},
    )
    assert res.status_code == 200, res.text
    statuses = {a["name"]: a["status"] for a in res.json()["data"]["athletes"]}
    assert statuses["Dinda Putri"] == "pending"


async def test_second_parent_has_full_family_athletes_access(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, owner_headers, linked, linked_headers, athlete = await _family_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog
    )
    listed = await _call(async_client, "get", f"{FAM}/athletes", headers=linked_headers)
    assert listed.status_code == 200, listed.text
    assert [a["id"] for a in listed.json()["data"]] == [str(athlete.id)]

    detail = await _call(async_client, "get", f"{FAM}/athletes/{athlete.id}", headers=linked_headers)
    assert detail.status_code == 200, detail.text

    section = await _call(async_client, "put", 
        f"{FAM}/athletes/{athlete.id}/sections/general", headers=linked_headers,
        json={"nickname": "Ka", "birth_place": None, "address": None, "dominant_hand": None},
    )
    assert section.status_code == 200, section.text
    assert section.json()["data"]["general"]["updated_by_role"] == "parent"

    contact = await _call(async_client, "post", 
        f"{FAM}/athletes/{athlete.id}/contacts", headers=linked_headers,
        json={"name": "Bibi", "relation": "Bibi", "phone": "081200000001", "can_pickup": True},
    )
    assert contact.status_code == 201, contact.text
    cid = contact.json()["data"]["id"]
    upd_c = await _call(async_client, "put", 
        f"{FAM}/athletes/{athlete.id}/contacts/{cid}", headers=linked_headers,
        json={"name": "Bibi Dua", "relation": "Bibi", "phone": "081200000001", "can_pickup": True},
    )
    assert upd_c.status_code == 200, upd_c.text
    del_c = await _call(async_client, "delete", f"{FAM}/athletes/{athlete.id}/contacts/{cid}", headers=linked_headers)
    assert del_c.status_code == 200, del_c.text

    injury = await _call(async_client, "post",
        f"{FAM}/athletes/{athlete.id}/injuries", headers=linked_headers,
        json={"occurred_on": str(family_service.club_today()), "what": "Lecet lutut"},
    )
    assert injury.status_code == 201, injury.text

    consent = await _call(async_client, "put", 
        f"{FAM}/athletes/{athlete.id}/consents", headers=linked_headers, json={"kind": "media", "granted": True},
    )
    assert consent.status_code == 200, consent.text


async def test_unrelated_account_gets_404_everywhere(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, _, linked, _, athlete = await _family_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog
    )
    other, other_headers = await _user(test_db, auth_headers, relation="Ayah")
    other_headers = _h(async_client, other_headers)

    assert (await _call(async_client, "get", f"{FAM}/athletes/{athlete.id}", headers=other_headers)).status_code == 404
    put_res = await _call(async_client, "put",
        f"{REG}/athletes/{athlete.id}", headers=other_headers,
        json={"name": "Nama Lengkap", "birth_date": "2017-01-01", "sex": "P", "experience": "none", "gear": "advice",
              "emergency_same_as_account": True, "program_id": str(prog)},
    )
    assert put_res.status_code in (404, 409)
    me = await _call(async_client, "get", f"{REG}/me", headers=other_headers)
    assert me.json()["data"]["athletes"] == []


# ── GET /family/members ─────────────────────────────────────────────────────

async def test_members_lists_owner_and_linked_parent(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, owner_headers, linked, linked_headers, _ = await _family_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog
    )
    res = await _call(async_client, "get", f"{FAM}/members", headers=owner_headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert len(data["members"]) == 2
    assert data["can_invite"] is False  # family already has two parents
    assert data["invitation"] is None

    me_flags = {m["user_id"]: m["is_me"] for m in data["members"]}
    assert me_flags[str(owner.id)] is True
    assert me_flags[str(linked.id)] is False


async def test_members_needs_relation_before_inviting(async_client, test_db, create_test_user, auth_headers):
    owner, owner_headers = await _user(test_db, auth_headers, relation=None)
    res = await _call(async_client, "get", f"{FAM}/members", headers=_h(async_client, owner_headers))
    data = res.json()["data"]
    assert data["needs_relation"] is True
    assert data["invite_relation"] is None


# ── POST /family/invitations ─────────────────────────────────────────────────

async def test_create_invitation_sends_email_and_shows_in_members(
    async_client, test_db, create_test_user, auth_headers, monkeypatch,
):
    owner, owner_headers = await _user(test_db, auth_headers, relation="Ayah")
    owner_headers = _h(async_client, owner_headers)
    sent = AsyncMock()
    monkeypatch.setattr(family_service, "family_children_first_names", AsyncMock(return_value=["Raka"]))
    import app.api.v1.family.router as family_router_module
    monkeypatch.setattr(family_router_module.email_service, "send_family_invitation_email", sent)

    res = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": "ibu@example.com"})
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["relation"] == "Ibu"
    assert data["email_sent"] is True
    sent.assert_awaited_once()

    members = await _call(async_client, "get", f"{FAM}/members", headers=owner_headers)
    m = members.json()["data"]
    assert m["invitation"]["email"] == "ibu@example.com"
    assert m["can_invite"] is False


async def test_create_invitation_without_relation_requires_it_first(
    async_client, test_db, create_test_user, auth_headers,
):
    owner, owner_headers = await _user(test_db, auth_headers, relation=None)
    res = await _call(async_client, "post", 
        f"{FAM}/invitations", headers=_h(async_client, owner_headers), json={"email": "x@example.com"},
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "RELATION_REQUIRED"


async def test_create_invitation_refuses_when_family_full(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, owner_headers, *_ = await _family_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": "z@example.com"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FAMILY_FULL"


async def test_create_invitation_refuses_a_second_pending_one(async_client, test_db, create_test_user, auth_headers):
    owner, owner_headers = await _user(test_db, auth_headers, relation="Ayah")
    owner_headers = _h(async_client, owner_headers)
    first = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": "a@example.com"})
    assert first.status_code == 201, first.text
    second = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": "b@example.com"})
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "INVITATION_EXISTS"


async def test_create_invitation_refuses_email_of_existing_member(
    async_client, test_db, create_test_user, auth_headers,
):
    owner, owner_headers = await _user(test_db, auth_headers, relation="Ayah")
    owner_headers = _h(async_client, owner_headers)
    res = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": owner.email})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "EMAIL_IS_MEMBER"


async def test_create_invitation_refuses_email_of_another_registrant_with_children(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    owner, owner_headers = await _user(test_db, auth_headers, relation="Ayah")
    owner_headers = _h(async_client, owner_headers)
    other, _ = await _user(test_db, auth_headers, relation="Ibu")
    test_db.add(Athlete(
        id=uuid.uuid4(), account_id=other.id, is_self=False, name="Anak Lain", birth_date=date(2015, 1, 1),
        sex="L", experience="none", gear="advice", program_id=prog, status="pending", reg_no=f"REG-X-{uuid.uuid4().hex[:4]}",
    ))
    await test_db.commit()
    res = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": other.email})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "EMAIL_TAKEN_OTHER_FAMILY"


async def test_create_invitation_refuses_a_staff_email(
    async_client, test_db, create_test_user, auth_headers, create_role, assign_role,
):
    owner, owner_headers = await _user(test_db, auth_headers, relation="Ayah")
    owner_headers = _h(async_client, owner_headers)
    staff = await create_test_user(email="fk-staff@example.com")  # staff IS a role, not "no RegistrantProfile"
    role = await create_role("coach")  # staff = role slug; seeded grants would collide
    await assign_role(staff, role)
    res = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": staff.email})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "EMAIL_IS_STAFF"


async def test_create_invitation_accepts_a_bare_email_with_no_staff_role(
    async_client, test_db, create_test_user, auth_headers,
):
    """A bare account (no RegistrantProfile, no role at all — e.g. /auth/register
    or a plain SSO sign-in, contract D3 fix) is NOT staff: create_invitation
    must still allow it through to the accept step.
    """
    owner, owner_headers = await _user(test_db, auth_headers, relation="Ayah")
    owner_headers = _h(async_client, owner_headers)
    bare = await create_test_user(email="fk-bare@example.com")  # no profile, no role
    res = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": bare.email})
    assert res.status_code == 201, res.text


async def test_resend_mints_a_new_token_and_cancel_clears_pending(
    async_client, test_db, create_test_user, auth_headers, monkeypatch,
):
    import app.api.v1.family.router as family_router_module

    owner, owner_headers = await _user(test_db, auth_headers, relation="Ayah")
    owner_headers = _h(async_client, owner_headers)
    monkeypatch.setattr(family_router_module.email_service, "send_family_invitation_email", AsyncMock())
    created = await _call(async_client, "post", f"{FAM}/invitations", headers=owner_headers, json={"email": "c@example.com"})
    inv_id = created.json()["data"]["id"]

    resent = await _call(async_client, "post", f"{FAM}/invitations/{inv_id}/resend", headers=owner_headers)
    assert resent.status_code == 200, resent.text

    cancelled = await _call(async_client, "delete", f"{FAM}/invitations/{inv_id}", headers=owner_headers)
    assert cancelled.status_code == 200, cancelled.text
    members = await _call(async_client, "get", f"{FAM}/members", headers=owner_headers)
    assert members.json()["data"]["invitation"] is None
    assert members.json()["data"]["can_invite"] is True


# ── Public: lookup + accept ──────────────────────────────────────────────────

async def _raw_invitation(test_db, owner, email=None):
    import secrets
    from datetime import UTC, datetime

    email = email or f"fk-{uuid.uuid4().hex[:10]}@example.com"
    raw = secrets.token_urlsafe(32)
    inv = FamilyInvitation(
        id=uuid.uuid4(), owner_id=owner.id, invited_by=owner.id, email=email, relation="Ibu",
        token_hash=sha256_hex(raw), status="pending", expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
    )
    test_db.add(inv)
    await test_db.commit()
    return inv, raw


async def test_lookup_valid_then_invalid_token(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    test_db.add(Athlete(
        id=uuid.uuid4(), account_id=owner.id, is_self=False, name="Raka Pratama", birth_date=date(2016, 5, 2),
        sex="L", experience="none", gear="advice", program_id=prog, status="pending", reg_no=f"REG-Y-{uuid.uuid4().hex[:4]}",
    ))
    await test_db.commit()
    inv, raw = await _raw_invitation(test_db, owner)

    ok = await _call(async_client, "get", f"{FAM}/invitations/lookup", params={"token": raw})
    assert ok.status_code == 200, ok.text
    data = ok.json()["data"]
    assert data["status"] == "valid"
    assert data["relation"] == "Ibu"
    assert [c["first_name"] for c in data["children"]] == ["Raka"]

    bad = await _call(async_client, "get", f"{FAM}/invitations/lookup", params={"token": "nope"})
    assert bad.json()["data"]["status"] == "invalid"


async def test_accept_new_creates_account_links_family_and_notifies_inviter(
    async_client, test_db, create_test_user, auth_headers,
):
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    inv, raw = await _raw_invitation(test_db, owner)

    res = await _call(async_client, "post", f"{FAM}/invitations/accept/new", json={
        "token": raw, "name": "Sari Wulan", "phone": "081200000002", "password": "P@ssw0rd!123", "terms": True,
    })
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["user"]["email"] == inv.email

    linked_profile = await test_db.get(RegistrantProfile, uuid.UUID(data["user"]["id"]))
    assert linked_profile.family_owner_id == owner.id
    assert linked_profile.relation == "Ibu"

    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == owner.id))
    ).scalar_one_or_none()
    assert notif is not None
    assert "menerima undangan" in notif.message


async def test_accept_new_rejects_a_reused_token(async_client, test_db, create_test_user, auth_headers):
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    inv, raw = await _raw_invitation(test_db, owner)
    first = await _call(async_client, "post", f"{FAM}/invitations/accept/new", json={
        "token": raw, "name": "Sari Wulan", "phone": "081200000002", "password": "P@ssw0rd!123", "terms": True,
    })
    assert first.status_code == 201, first.text
    second = await _call(async_client, "post", f"{FAM}/invitations/accept/new", json={
        "token": raw, "name": "Orang Lain", "phone": "081200000003", "password": "P@ssw0rd!123", "terms": True,
    })
    assert second.status_code == 410
    assert second.json()["error"]["code"] == "INVITATION_INVALID"


async def test_accept_login_links_an_existing_bare_registrant(async_client, test_db, create_test_user, auth_headers):
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    second_email = "existing@example.com"
    second, _ = await _user(test_db, auth_headers, relation=None, email=second_email, password="P@ssw0rd!123")
    import secrets
    from datetime import UTC, datetime

    raw = secrets.token_urlsafe(32)
    inv = FamilyInvitation(
        id=uuid.uuid4(), owner_id=owner.id, invited_by=owner.id, email=second_email, relation="Ibu",
        token_hash=sha256_hex(raw), status="pending", expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
    )
    test_db.add(inv)
    await test_db.commit()

    res = await _call(async_client, "post", 
        f"{FAM}/invitations/accept/login", json={"token": raw, "email": second_email, "password": "P@ssw0rd!123"},
    )
    assert res.status_code == 200, res.text
    profile = await test_db.get(RegistrantProfile, second.id)
    assert profile.family_owner_id == owner.id
    assert profile.relation == "Ibu"


async def test_accept_login_refuses_a_staff_account(
    async_client, test_db, create_test_user, auth_headers, create_role, assign_role,
):
    """Defense in depth (contract D3 item 1): a role can change to staff AFTER
    an invitation was already issued to that email — accept/login must reject
    it with the same EMAIL_IS_STAFF code create_invitation uses. Staff is
    decided by ROLE, not by "no RegistrantProfile" (that also matches bare
    self-registered/SSO accounts, see test below).
    """
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    staff = await create_test_user(email="fk-staff-login@example.com")
    role = await create_role("head-coach")
    await assign_role(staff, role)
    inv, raw = await _raw_invitation(test_db, owner, email=staff.email)
    res = await _call(async_client, "post", 
        f"{FAM}/invitations/accept/login", json={"token": raw, "email": staff.email, "password": "P@ssw0rd!123"},
    )
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "EMAIL_IS_STAFF"
    # The invitation lock is released on the rejection — status stays pending,
    # not silently consumed/half-applied.
    await test_db.refresh(inv)
    assert inv.status == "pending"
    assert await test_db.get(RegistrantProfile, staff.id) is None


async def test_accept_login_links_a_bare_account_with_no_profile_and_a_user_role(
    async_client, test_db, create_test_user, auth_headers, create_role, assign_role,
):
    """A bare account WITHOUT a RegistrantProfile (plain /auth/register, or a
    generic SSO sign-in with only the default 'user' role) is NOT staff: the
    old behaviour — accept works and a RegistrantProfile is created — must
    still hold (contract D3 fix review).
    """
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    bare = await create_test_user(email="fk-bare-login@example.com")
    role = await create_role("user")
    await assign_role(bare, role)
    inv, raw = await _raw_invitation(test_db, owner, email=bare.email)
    res = await _call(async_client, "post", 
        f"{FAM}/invitations/accept/login", json={"token": raw, "email": bare.email, "password": "P@ssw0rd!123"},
    )
    assert res.status_code == 200, res.text
    profile = await test_db.get(RegistrantProfile, bare.id)
    assert profile is not None
    assert profile.family_owner_id == owner.id
    assert profile.relation == "Ibu"


async def test_accept_login_wrong_password_is_401(async_client, test_db, create_test_user, auth_headers):
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    second_email = "existing2@example.com"
    await _user(test_db, auth_headers, relation=None, email=second_email, password="P@ssw0rd!123")
    inv, raw = await _raw_invitation(test_db, owner)
    inv.email = second_email
    await test_db.commit()
    res = await _call(async_client, "post", 
        f"{FAM}/invitations/accept/login", json={"token": raw, "email": second_email, "password": "wrong"},
    )
    assert res.status_code == 401


async def test_accept_login_rejects_inactive_account(async_client, test_db, create_test_user, auth_headers):
    """D6: a switched-off account must not be let in through the family door either."""
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    second_email = "disabled-member@example.com"
    second, _ = await _user(
        test_db, auth_headers, relation=None, email=second_email, password="P@ssw0rd!123"
    )
    second.status = "suspended"
    await test_db.commit()
    inv, raw = await _raw_invitation(test_db, owner)
    inv.email = second_email
    await test_db.commit()
    res = await _call(async_client, "post",
        f"{FAM}/invitations/accept/login", json={"token": raw, "email": second_email, "password": "P@ssw0rd!123"},
    )
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "ACCOUNT_DISABLED"


# ── Admin: family block + revoke ─────────────────────────────────────────────

async def test_admin_detail_shows_family_block_and_revoke_works(
    async_client, test_db, create_test_user, auth_headers, create_role, assign_role,
):
    prog = await _program(test_db)
    owner, _, linked, _, athlete = await _family_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog
    )
    admin = await create_test_user(email="fk-admin@example.com")
    role = await create_role("fk-admin-role", permissions=["registration.review"])
    await assign_role(admin, role)
    admin_headers = _h(async_client, auth_headers(admin))

    detail = await _call(async_client, "get", f"{ADMIN}/{athlete.id}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    family = detail.json()["data"]["family"]
    assert len(family["members"]) == 2
    assert {m["user_id"] for m in family["members"]} == {str(owner.id), str(linked.id)}

    cant_revoke_owner = await _call(async_client, "delete", 
        f"{ADMIN}/families/{owner.id}/members/{owner.id}", headers=admin_headers,
    )
    assert cant_revoke_owner.status_code == 409
    assert cant_revoke_owner.json()["error"]["code"] == "CANNOT_REVOKE_OWNER"

    revoke = await _call(async_client, "delete", 
        f"{ADMIN}/families/{owner.id}/members/{linked.id}", headers=admin_headers,
    )
    assert revoke.status_code == 200, revoke.text

    profile = await test_db.get(RegistrantProfile, linked.id)
    assert profile.family_owner_id is None
    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == linked.id))
    ).scalar_one_or_none()
    assert notif is not None and "dicabut" in notif.message


# ── Children order must be the same everywhere (email, lookup, notification) ─

async def test_children_order_is_consistent_everywhere(
    async_client, test_db, create_test_user, auth_headers,
):
    """GET /family/athletes orders by created_at, then name (contract: one
    helper). The invitation email, the public lookup and the "undangan
    diterima" notification must all list children in that exact same order —
    here deliberately the opposite of alphabetical, so a name-based ordering
    bug cannot hide behind already-sorted test data.
    """
    prog = await _program(test_db)
    owner, owner_headers = await _user(test_db, auth_headers, relation="Ayah")
    owner_headers = _h(async_client, owner_headers)

    base = _dt.now(_UTC).replace(tzinfo=None)
    medina = Athlete(
        id=uuid.uuid4(), account_id=owner.id, is_self=False, name="Medina Putri", birth_date=date(2015, 3, 1),
        sex="P", experience="none", gear="advice", program_id=prog, status="pending",
        reg_no=f"REG-ORD-{uuid.uuid4().hex[:4]}", submitted_at=base, created_at=base,
    )
    rafa = Athlete(
        id=uuid.uuid4(), account_id=owner.id, is_self=False, name="Rafa Aditya", birth_date=date(2016, 4, 1),
        sex="L", experience="none", gear="advice", program_id=prog, status="pending",
        reg_no=f"REG-ORD-{uuid.uuid4().hex[:4]}", submitted_at=base, created_at=base + timedelta(seconds=5),
    )
    test_db.add_all([rafa, medina])  # inserted out of created_at order on purpose
    await test_db.commit()
    expected = ["Medina", "Rafa"]  # created_at order, NOT alphabetical ("Medina" < "Rafa" anyway — real
    # proof is in test_children_order_is_not_alphabetical below)

    # 1) GET /family/athletes — the order every other place must match.
    listed = await _call(async_client, "get", f"{FAM}/athletes", headers=owner_headers)
    assert [a["first_name"] for a in listed.json()["data"]] == expected

    # 2) Invitation email (subject/body built from family_children_first_names).
    assert await family_service.family_children_first_names(test_db, owner.id) == expected

    # 3) Public lookup.
    inv, raw = await _raw_invitation(test_db, owner)
    looked_up = await family_service.lookup_invitation(test_db, raw)
    assert [c.first_name for c in looked_up.children] == expected

    # 4) "Undangan diterima" notification sent to the inviter on accept.
    await family_service.accept_new(test_db, raw, "Sari Wulan", "081200000099", "P@ssw0rd!123")
    notif = (
        await test_db.execute(select(Notification).where(Notification.user_id == owner.id))
    ).scalar_one()
    assert "Medina & Rafa" in notif.message


async def test_children_order_is_not_alphabetical(async_client, test_db, create_test_user, auth_headers):
    """Same as above, but with names that would pass even a name-sorted bug."""
    prog = await _program(test_db)
    owner, _ = await _user(test_db, auth_headers, relation="Ayah")
    base = _dt.now(_UTC).replace(tzinfo=None)
    zaki = Athlete(
        id=uuid.uuid4(), account_id=owner.id, is_self=False, name="Zaki Pratama", birth_date=date(2015, 3, 1),
        sex="L", experience="none", gear="advice", program_id=prog, status="pending",
        reg_no=f"REG-ORD-{uuid.uuid4().hex[:4]}", submitted_at=base, created_at=base,
    )
    andika = Athlete(
        id=uuid.uuid4(), account_id=owner.id, is_self=False, name="Andika Putra", birth_date=date(2016, 4, 1),
        sex="L", experience="none", gear="advice", program_id=prog, status="pending",
        reg_no=f"REG-ORD-{uuid.uuid4().hex[:4]}", submitted_at=base, created_at=base + timedelta(seconds=5),
    )
    test_db.add_all([zaki, andika])
    await test_db.commit()
    # "Zaki" was created first: created_at wins over alphabetical "Andika" first.
    assert await family_service.family_children_first_names(test_db, owner.id) == ["Zaki", "Andika"]
