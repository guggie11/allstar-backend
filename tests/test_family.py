"""Profil anak, Tahap 1 (desain v6, papan 3.8 / 3.8b) — /api/v1/family."""
import uuid
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from app.api.v1.family import service as family_service
from app.api.v1.registration.service import club_today
from app.core.seed import seed_roles
from app.models.audit import AuditLog
from app.models.family import AthleteContact, AthleteFile, AthleteInjury, AthleteProfile
from app.models.notification import Notification
from app.models.rbac import Role, UserRole
from app.models.registration import Athlete, RegistrantProfile, RegistrationConsent
from app.models.training import Program, Venue
from app.models.user import User

API = "/api/v1/family"


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("fam-%@example.com"))))]
    athletes = [a for a, in (await test_db.execute(select(Athlete.id).where(Athlete.account_id.in_(users))))]
    await test_db.execute(delete(AthleteFile).where(AthleteFile.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteContact).where(AthleteContact.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteInjury).where(AthleteInjury.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteProfile).where(AthleteProfile.athlete_id.in_(athletes)))
    await test_db.execute(delete(RegistrationConsent).where(RegistrationConsent.athlete_id.in_(athletes)))
    await test_db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("Fam prog %"))))]
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(Venue).where(Venue.name.like("Fam venue %")))
    await test_db.commit()


async def _program(test_db) -> uuid.UUID:
    venue = Venue(id=uuid.uuid4(), name=f"Fam venue {uuid.uuid4().hex[:6]}")
    prog = Program(id=uuid.uuid4(), name=f"Fam prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add_all([venue, prog])
    await test_db.commit()
    return prog.id


async def _parent_with_athlete(
    async_client, test_db, create_test_user, auth_headers, program_id, *, status="pending", is_self=False, **kw,
):
    email = f"fam-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email)
    test_db.add(RegistrantProfile(user_id=user.id, kind="self" if is_self else "parent",
                                   phone="081234567890", relation=None if is_self else "Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=is_self, name=kw.pop("name", "Raka Pratama"),
        birth_date=kw.pop("birth_date", date(2016, 5, 2)), sex="L", experience="none", gear="advice",
        program_id=program_id, status=status, reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}",
        submitted_at=kw.pop("submitted_at", None), media_consent=kw.pop("media_consent", False),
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


# ── Ownership (_own_athlete, contract: 404 not 403, draft is also "missing") ─

async def test_another_accounts_athlete_is_not_found(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, _ = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    _, _, other_headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.get(f"{API}/athletes/{athlete.id}", headers=other_headers)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"


async def test_a_draft_athlete_is_not_found_here_either(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog, status="draft")
    res = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"


# ── List & detail ────────────────────────────────────────────────────────────

async def test_list_shows_only_this_accounts_sent_athletes(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.get(f"{API}/athletes", headers=headers)
    assert res.status_code == 200, res.text
    items = res.json()["data"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == str(athlete.id)
    assert (item["first_name"], item["initials"]) == ("Raka", "RP")
    assert item["level"] is None and item["coach"] is None
    assert item["program"]["id"] == str(prog)


async def test_detail_has_every_section_and_static_documents(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert res.status_code == 200, res.text
    d = res.json()["data"]
    assert d["school"] is not None
    assert d["general"] == {
        "nickname": None, "birth_place": None, "address": None, "dominant_hand": None,
        "updated_at": None, "updated_by_role": None,
    }
    assert d["health"]["height_cm"] is None and d["health"]["weight_kg"] is None
    assert d["gear"]["registration_gear"] == "advice"
    assert [doc["key"] for doc in d["documents"]] == ["birth_cert", "school_card", "health_letter", "pas_photo"]
    assert all(doc["status"] == "missing" and doc["file"] is None for doc in d["documents"])
    assert d["cover"] is None
    assert d["photo_count"] == 0
    assert d["cover_photo_id"] is None


async def test_an_adult_athletes_school_section_is_absent(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog, is_self=True, birth_date=date(1995, 1, 1),
        emergency_same_as_account=False, emergency_name="Teman", emergency_phone="081200000000",
    )
    res = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["school"] is None


# ── Sections ─────────────────────────────────────────────────────────────────

async def test_general_section_is_trimmed_and_blank_becomes_null(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.put(
        f"{API}/athletes/{athlete.id}/sections/general", headers=headers,
        json={"nickname": "  Ka  ", "birth_place": "  ", "address": "Jl. Mawar 1", "dominant_hand": "right"},
    )
    assert res.status_code == 200, res.text
    general = res.json()["data"]["general"]
    assert general["nickname"] == "Ka"
    assert general["birth_place"] is None
    assert general["address"] == "Jl. Mawar 1"
    assert general["updated_by_role"] == "parent"
    assert general["updated_at"] is not None


async def test_general_section_rejects_an_unknown_dominant_hand(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.put(
        f"{API}/athletes/{athlete.id}/sections/general", headers=headers,
        json={"dominant_hand": "neither"},
    )
    assert res.status_code == 422


async def test_school_section_is_404_for_an_adult_athlete(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog, is_self=True, birth_date=date(1995, 1, 1),
        emergency_same_as_account=False, emergency_name="Teman", emergency_phone="081200000000",
    )
    res = await async_client.put(
        f"{API}/athletes/{athlete.id}/sections/school", headers=headers, json={"school_name": "SDN 1"},
    )
    assert res.status_code == 404


async def test_health_section_also_updates_athlete_allergy_and_condition(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.put(
        f"{API}/athletes/{athlete.id}/sections/health", headers=headers,
        json={"blood_type": "O", "allergy": "Debu", "health_condition": "Asma ringan"},
    )
    assert res.status_code == 200, res.text
    health = res.json()["data"]["health"]
    assert (health["blood_type"], health["allergy"], health["health_condition"]) == ("O", "Debu", "Asma ringan")
    # Re-read through the API (not a bare ORM reselect): Athlete's eager-loaded
    # relationships + a raw test_db.expire_all() trip a greenlet/Python 3.14
    # incompatibility unrelated to this feature — avoided here, not patched.
    again = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert (again.json()["data"]["health"]["allergy"], again.json()["data"]["health"]["health_condition"]) == (
        "Debu", "Asma ringan",
    )


async def test_audit_for_a_section_write_names_fields_not_values(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    user, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.put(
        f"{API}/athletes/{athlete.id}/sections/general", headers=headers,
        json={"address": "Jl. Rahasia No. 7"},
    )
    assert res.status_code == 200, res.text
    entry = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.module == "family",
                                    AuditLog.action == "update_section")
        )
    ).scalars().first()
    assert entry is not None
    # Only the field that actually changed, no section name among them.
    assert entry.new_value == {"section": "general", "fields": ["address"]}
    assert "Jl. Rahasia No. 7" not in str(entry.new_value)


async def test_audit_only_lists_fields_whose_value_actually_changed(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    user, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = await async_client.put(
        f"{API}/athletes/{athlete.id}/sections/general", headers=headers, json={"address": "Jl. Mawar 1"},
    )
    assert first.status_code == 200, first.text
    # Re-sending the same address, plus a blank nickname (already NULL — no
    # real change either: blank still trims to None).
    second = await async_client.put(
        f"{API}/athletes/{athlete.id}/sections/general", headers=headers,
        json={"address": "Jl. Mawar 1", "nickname": "  "},
    )
    assert second.status_code == 200, second.text
    entries = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.module == "family",
                                    AuditLog.action == "update_section")
            .order_by(AuditLog.created_at)
        )
    ).scalars().all()
    assert entries[0].new_value == {"section": "general", "fields": ["address"]}
    assert entries[1].new_value == {"section": "general", "fields": []}


async def test_consent_audit_stores_kind_and_granted_not_wrapped_in_fields(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    user, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.put(
        f"{API}/athletes/{athlete.id}/consents", headers=headers, json={"kind": "ai", "granted": True},
    )
    assert res.status_code == 200, res.text
    entry = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.module == "family",
                                    AuditLog.action == "set_consent")
        )
    ).scalars().first()
    assert entry is not None
    assert entry.new_value == {"kind": "ai", "granted": True}


# ── Account-holder as emergency contact 1 ───────────────────────────────────

async def test_account_holder_is_emergency_contact_when_flagged(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog, emergency_same_as_account=True,
    )
    res = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert res.json()["data"]["account_holder"]["is_emergency_contact"] is True

    conflict = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Pak Budi", "relation": "Paman", "phone": "081200000002", "emergency_order": 1},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "CONTACT_ORDER_TAKEN"


async def test_order_one_is_free_when_account_holder_is_not_the_emergency_contact(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog, emergency_same_as_account=False,
    )
    res = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert res.json()["data"]["account_holder"]["is_emergency_contact"] is False

    ok = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Nenek Ani", "relation": "Nenek", "phone": "081200000003", "emergency_order": 1},
    )
    assert ok.status_code == 201, ok.text


# ── Contacts ─────────────────────────────────────────────────────────────────


async def test_contacts_are_capped_at_six(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    for i in range(6):
        res = await async_client.post(
            f"{API}/athletes/{athlete.id}/contacts", headers=headers,
            json={"name": f"Kontak {i}", "relation": "Paman", "phone": "081200000001"},
        )
        assert res.status_code == 201, res.text
    seventh = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Kontak 7", "relation": "Paman", "phone": "081200000001"},
    )
    assert seventh.status_code == 422
    assert seventh.json()["error"]["code"] == "CONTACT_LIMIT"


async def test_two_contacts_cannot_share_an_emergency_order(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog, emergency_same_as_account=False,
    )
    first = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Ibu Sari", "relation": "Ibu", "phone": "081200000001", "emergency_order": 1},
    )
    assert first.status_code == 201, first.text
    second = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Pak Budi", "relation": "Paman", "phone": "081200000002", "emergency_order": 1},
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "CONTACT_ORDER_TAKEN"


async def test_a_contact_can_be_updated_and_deleted(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Ibu Sari", "relation": "Ibu", "phone": "081200000001"},
    )
    cid = created.json()["data"]["id"]
    up = await async_client.put(
        f"{API}/athletes/{athlete.id}/contacts/{cid}", headers=headers,
        json={"name": "Ibu Sari W", "relation": "Ibu", "phone": "081200000009", "can_pickup": True},
    )
    assert up.status_code == 200, up.text
    assert up.json()["data"]["can_pickup"] is True
    deleted = await async_client.delete(f"{API}/athletes/{athlete.id}/contacts/{cid}", headers=headers)
    assert deleted.status_code == 200
    gone = (await test_db.execute(select(AthleteContact).where(AthleteContact.id == uuid.UUID(cid)))).scalar_one_or_none()
    assert gone is None


async def test_update_contact_audit_lists_only_fields_that_changed(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    user, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    created = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Ibu Sari", "relation": "Ibu", "phone": "081200000001", "can_pickup": False},
    )
    cid = created.json()["data"]["id"]
    # Only can_pickup actually changes; the rest is resent unchanged.
    up = await async_client.put(
        f"{API}/athletes/{athlete.id}/contacts/{cid}", headers=headers,
        json={"name": "Ibu Sari", "relation": "Ibu", "phone": "081200000001", "can_pickup": True},
    )
    assert up.status_code == 200, up.text
    entry = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.module == "family",
                                    AuditLog.action == "update_contact")
        )
    ).scalars().first()
    assert entry is not None
    assert entry.new_value == {"fields": ["can_pickup"]}


# ── Contacts: deferred-constraint race (same session, exercises the catch) ──

async def test_the_savepoint_catch_turns_a_unique_violation_into_409(
    async_client, test_db, create_test_user, auth_headers, monkeypatch,
):
    """SQLite has no real second connection for a true race (see the Postgres
    concurrency test), but the SAVEPOINT + IntegrityError catch itself can
    still be proven here: force `_check_order_conflict`'s pre-check to miss
    (as if another request had just taken the slot) and confirm the DB's own
    unique constraint is still caught as 409, not a bare 500.
    """
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(
        async_client, test_db, create_test_user, auth_headers, prog, emergency_same_as_account=False,
    )
    first = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Ibu Sari", "relation": "Ibu", "phone": "081200000001", "emergency_order": 1},
    )
    assert first.status_code == 201, first.text

    monkeypatch.setattr(family_service, "_check_order_conflict", AsyncMock(return_value=None))
    second = await async_client.post(
        f"{API}/athletes/{athlete.id}/contacts", headers=headers,
        json={"name": "Pak Budi", "relation": "Paman", "phone": "081200000002", "emergency_order": 1},
    )
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "CONTACT_ORDER_TAKEN"


# ── Injuries ─────────────────────────────────────────────────────────────────

async def test_an_injury_date_cannot_be_in_the_future(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.post(
        f"{API}/athletes/{athlete.id}/injuries", headers=headers,
        json={"occurred_on": (club_today() + timedelta(days=1)).isoformat(), "what": "Keseleo"},
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "INJURY_DATE_FUTURE"


async def test_an_injury_date_cannot_be_before_the_athletes_birth(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await async_client.post(
        f"{API}/athletes/{athlete.id}/injuries", headers=headers,
        json={"occurred_on": "2000-01-01", "what": "Keseleo"},
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "INJURY_DATE_BEFORE_BIRTH"


async def test_reporting_an_injury_notifies_only_head_coaches(
    async_client, test_db, create_test_user, auth_headers,
):
    await seed_roles(test_db)
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)

    hc_role = (await test_db.execute(select(Role).where(Role.name == "Head Coach"))).scalar_one()
    coach_role = (await test_db.execute(select(Role).where(Role.slug == "coach"))).scalar_one()
    hc_user = await create_test_user(email=f"fam-{uuid.uuid4().hex[:10]}@example.com")
    coach_user = await create_test_user(email=f"fam-{uuid.uuid4().hex[:10]}@example.com")
    test_db.add_all([UserRole(user_id=hc_user.id, role_id=hc_role.id), UserRole(user_id=coach_user.id, role_id=coach_role.id)])
    await test_db.commit()

    res = await async_client.post(
        f"{API}/athletes/{athlete.id}/injuries", headers=headers,
        json={"occurred_on": club_today().isoformat(), "what": "Keseleo di pergelangan kaki", "care": "Kompres es"},
    )
    assert res.status_code == 201, res.text
    assert res.json()["data"]["status"] == "waiting"
    assert res.json()["data"]["source"] == "parent"

    notification = (
        await test_db.execute(select(Notification).where(Notification.user_id == hc_user.id))
    ).scalar_one()
    assert notification.title == "Laporan cedera: Raka Pratama"
    assert notification.link is None
    assert "Kompres es" not in notification.message  # care is not in the notification
    date_id = family_service._id_date(club_today())
    assert notification.message == f"{date_id} · Keseleo di pergelangan kaki. Dilaporkan Test User (Ibu)."

    notified = {
        n.user_id for n in (await test_db.execute(select(Notification))).scalars().all()
    }
    assert hc_user.id in notified
    assert coach_user.id not in notified


# ── Consents ─────────────────────────────────────────────────────────────────

async def test_consent_history_keeps_the_latest_and_syncs_media_consent(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog, media_consent=False)

    first = await async_client.put(
        f"{API}/athletes/{athlete.id}/consents", headers=headers, json={"kind": "media", "granted": True},
    )
    assert first.status_code == 200, first.text
    # Re-read through the API, not a bare ORM reselect (see note above).
    after_first = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert after_first.json()["data"]["consents"]["media"]["granted"] is True

    second = await async_client.put(
        f"{API}/athletes/{athlete.id}/consents", headers=headers, json={"kind": "media", "granted": False},
    )
    assert second.status_code == 200

    detail = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    consents = detail.json()["data"]["consents"]
    assert consents["media"]["granted"] is False
    assert consents["internal"] == {"granted": False, "updated_at": None}


async def test_a_never_set_consent_defaults_false_except_media(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog, media_consent=True)
    res = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    consents = res.json()["data"]["consents"]
    assert consents["media"] == {"granted": True, "updated_at": None}
    assert consents["ai"] == {"granted": False, "updated_at": None}


async def test_consent_tie_break_on_identical_given_at_favors_the_one_inserted_last(
    async_client, test_db, create_test_user, auth_headers,
):
    """Two rows for the same (athlete, kind) with the exact same `given_at`
    (e.g. two requests landing in the same tick) must still resolve to one
    deterministic winner: the one actually written last, via `seq` — not
    whichever the database happens to return first for a tied ORDER BY.
    """
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    same_instant = datetime(2026, 12, 21, 10, 0, 0)

    older = RegistrationConsent(
        id=uuid.uuid4(), athlete_id=athlete.id, kind="ai", granted=False,
        terms_version="v1", given_by=None, given_at=same_instant,
    )
    test_db.add(older)
    await test_db.commit()
    newer = RegistrationConsent(
        id=uuid.uuid4(), athlete_id=athlete.id, kind="ai", granted=True,
        terms_version="v1", given_by=None, given_at=same_instant,
    )
    test_db.add(newer)
    await test_db.commit()
    # Written later in real time (second db.add + commit above), even though
    # given_at ties exactly — seq (time_ns at insert) must differ and decide it.
    assert newer.seq > older.seq

    res = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert res.json()["data"]["consents"]["ai"]["granted"] is True
