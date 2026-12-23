"""Manajemen coach (design v3, board 10)."""
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.core.seed import SEED_MENUS, seed_role_permissions
from app.models.coach import CoachProfile
from app.models.rbac import Role, UserRole
from app.models.training import ClassLevel
from app.models.user import User, UserInvitation
from tests.test_training import _seeded, actor  # noqa: F401  (fixture)

API = "/api/v1/training/coach-profiles"
SEND = "app.api.v1.training.router.send_invitation_email"


def _email():
    return f"coach-{uuid.uuid4().hex[:8]}@example.com"


async def _roles_of(test_db, user_id):
    rows = await test_db.execute(
        select(Role.slug).join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == user_id)
    )
    return set(rows.scalars())


async def _add(async_client, headers, **extra):
    body = {"name": f"Coach {uuid.uuid4().hex[:4]}", "email": _email(), **extra}
    with patch(SEND, new=AsyncMock()):
        res = await async_client.post(API, json=body, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()["data"]["coach"]


@pytest.mark.asyncio
async def test_adding_a_coach_creates_an_invited_account_with_the_matching_role(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    email = _email()
    sent = AsyncMock()
    with patch(SEND, new=sent):
        res = await async_client.post(
            API,
            json={"name": "Rina", "email": email.upper(), "position": "head_coach", "phone": "0812",
                  "specialization": "Speed Slalom", "bio": "Pembina atlet Pro"},
            headers=headers,
        )
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    coach = data["coach"]
    assert (coach["name"], coach["email"], coach["position"], coach["status"]) == ("Rina", email, "head_coach", "active")
    assert coach["account_status"] == "pending" and coach["is_public"] is False
    assert data["invite_sent"] is True and data["invite_link"] is None
    sent.assert_awaited_once()
    assert sent.await_args.args[0] == email

    user = (await test_db.execute(select(User).where(User.email == email))).scalar_one()
    assert await _roles_of(test_db, user.id) >= {"head-coach"}
    assert "coach" not in await _roles_of(test_db, user.id)
    assert (await test_db.execute(select(UserInvitation).where(UserInvitation.user_id == user.id))).first()


@pytest.mark.asyncio
async def test_without_a_mail_server_the_invite_link_is_returned_once(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    with patch(SEND, new=AsyncMock(side_effect=OSError("no smtp"))):
        res = await async_client.post(API, json={"name": "Budi", "email": _email()}, headers=headers)
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["invite_sent"] is False
    assert "/accept-invitation?token=" in data["invite_link"]
    assert data["coach"]["position"] == "coach"


@pytest.mark.asyncio
async def test_an_existing_account_is_linked_once(async_client, test_db, actor, create_test_user):  # noqa: F811
    headers, _ = await actor()
    email = _email()
    user = await create_test_user(email=email, password="Str0ng@Pass1")
    with patch(SEND, new=AsyncMock()) as sent:
        res = await async_client.post(API, json={"name": "X", "email": email, "position": "assistant"}, headers=headers)
        assert res.status_code == 201, res.text
        sent.assert_not_awaited()  # an account that exists already has a login
    assert res.json()["data"]["coach"]["user_id"] == str(user.id)
    assert "coach" in await _roles_of(test_db, user.id)

    with patch(SEND, new=AsyncMock()):
        again = await async_client.post(API, json={"name": "X", "email": email}, headers=headers)
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_changing_position_swaps_the_role_but_not_for_yourself(async_client, test_db, actor):  # noqa: F811
    # A real Head Coach (only coach roles), so their own account can be linked.
    await actor()  # seeds roles and permissions
    await seed_role_permissions(test_db)
    head = (await test_db.execute(select(Role).where(Role.slug == "head-coach"))).scalar_one()
    headers, me = await actor(role=head)
    my_email = (await test_db.execute(select(User.email).where(User.id == me.id))).scalar_one()
    coach = await _add(async_client, headers)
    res = await async_client.patch(f"{API}/{coach['id']}", json={"position": "head_coach"}, headers=headers)
    assert res.status_code == 200, res.text
    roles = await _roles_of(test_db, uuid.UUID(coach["user_id"]))
    assert "head-coach" in roles and "coach" not in roles

    with patch(SEND, new=AsyncMock()):
        mine = (await async_client.post(API, json={"name": "Me", "email": my_email, "position": "head_coach"},
                                        headers=headers)).json()["data"]["coach"]
    res = await async_client.patch(f"{API}/{mine['id']}", json={"position": "coach"}, headers=headers)
    assert res.status_code == 409
    # Other fields of your own profile are fine.
    res = await async_client.patch(f"{API}/{mine['id']}", json={"phone": "0899"}, headers=headers)
    assert res.status_code == 200 and res.json()["data"]["phone"] == "0899"


@pytest.mark.asyncio
async def test_multiple_coaches_per_level(async_client, test_db, actor):  # noqa: F811
    """Decision 2: more than one coach per level; giving a level to a second
    coach no longer takes it from the first (replaces the old one-lead-coach rule)."""
    headers, _ = await actor()
    d = await _seeded(test_db)
    swift, sirius = d["level"]["Swift"].id, d["level"]["Sirius"].id
    a = await _add(async_client, headers)
    b = await _add(async_client, headers)

    res = await async_client.patch(f"{API}/{a['id']}", json={"level_ids": [str(swift), str(sirius)]}, headers=headers)
    assert sorted(res.json()["data"]["level_ids"]) == sorted([str(swift), str(sirius)])

    # Giving Swift to B keeps A on it too.
    res = await async_client.patch(f"{API}/{b['id']}", json={"level_ids": [str(swift)]}, headers=headers)
    assert res.json()["data"]["level_ids"] == [str(swift)]
    listed = {c["id"]: c for c in (await async_client.get(API, headers=headers)).json()["data"]}
    assert sorted(listed[a["id"]]["level_ids"]) == sorted([str(swift), str(sirius)])

    level_res = await async_client.get("/api/v1/training/class-levels", headers=headers)
    swift_row = next(lv for lv in level_res.json()["data"] if lv["id"] == str(swift))
    assert {c["id"] for c in swift_row["coaches"]} == {a["id"], b["id"]}

    # Dropping a level leaves it with no coaches, not an error.
    await async_client.patch(f"{API}/{a['id']}", json={"level_ids": []}, headers=headers)
    await async_client.patch(f"{API}/{b['id']}", json={"level_ids": []}, headers=headers)
    test_db.expire_all()
    row = await test_db.get(ClassLevel, sirius)
    assert row.coaches == []


@pytest.mark.asyncio
async def test_a_coach_who_leads_a_level_cannot_be_deleted(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    d = await _seeded(test_db)
    level = d["level"]["Canopus 3"].id
    coach = await _add(async_client, headers)
    await async_client.patch(f"{API}/{coach['id']}", json={"level_ids": [str(level)]}, headers=headers)

    res = await async_client.delete(f"{API}/{coach['id']}", headers=headers)
    assert res.status_code == 409

    await async_client.patch(f"{API}/{coach['id']}", json={"level_ids": []}, headers=headers)
    res = await async_client.delete(f"{API}/{coach['id']}", headers=headers)
    assert res.status_code == 200, res.text
    # The account stays, without the coach role.
    assert await test_db.get(User, uuid.UUID(coach["user_id"])) is not None
    assert not ({"coach", "head-coach"} & await _roles_of(test_db, uuid.UUID(coach["user_id"])))
    assert (await test_db.execute(select(CoachProfile).where(CoachProfile.id == uuid.UUID(coach["id"])))).first() is None


@pytest.mark.asyncio
async def test_profile_fields_disciplines_programs_and_certificates(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    d = await _seeded(test_db)
    disc = d["disc"]["Speed Slalom"].id
    prog = next(iter(d["program"].values())).id
    coach = await _add(async_client, headers)
    res = await async_client.patch(
        f"{API}/{coach['id']}",
        json={"status": "leave", "experience": "6 tahun melatih", "discipline_ids": [str(disc)],
              "program_ids": [str(prog)], "name": "Nama Baru"},
        headers=headers,
    )
    data = res.json()["data"]
    assert (data["status"], data["experience"], data["name"]) == ("leave", "6 tahun melatih", "Nama Baru")
    assert data["discipline_ids"] == [str(disc)] and data["program_ids"] == [str(prog)]

    res = await async_client.post(f"{API}/{coach['id']}/certifications",
                                  json={"name": "Lisensi pelatih", "valid_until": "2027-12-31"}, headers=headers)
    assert res.status_code == 201, res.text
    cert = res.json()["data"]["certifications"][0]
    assert (cert["name"], cert["valid_until"]) == ("Lisensi pelatih", "2027-12-31")
    res = await async_client.delete(f"{API}/{coach['id']}/certifications/{cert['id']}", headers=headers)
    assert res.json()["data"]["certifications"] == []

    res = await async_client.patch(f"{API}/{coach['id']}", json={"discipline_ids": [str(uuid.uuid4())]}, headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_public_order(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    # Start from no public coaches so the order covers exactly ours.
    for c in (await async_client.get(API, headers=headers)).json()["data"]:
        if c["is_public"]:
            await async_client.patch(f"{API}/{c['id']}", json={"is_public": False}, headers=headers)
    a = await _add(async_client, headers)
    b = await _add(async_client, headers)
    for c in (a, b):
        await async_client.patch(f"{API}/{c['id']}", json={"is_public": True}, headers=headers)
    listed = {c["id"]: c for c in (await async_client.get(API, headers=headers)).json()["data"]}
    assert listed[a["id"]]["public_order"] < listed[b["id"]]["public_order"]

    res = await async_client.put(f"{API}/public-order", json={"coach_ids": [b["id"], a["id"]]}, headers=headers)
    assert res.status_code == 200, res.text
    order = {c["id"]: c["public_order"] for c in res.json()["data"]}
    assert (order[b["id"]], order[a["id"]]) == (1, 2)

    # Leaving one out is refused: the order must name every public coach.
    res = await async_client.put(f"{API}/public-order", json={"coach_ids": [a["id"]]}, headers=headers)
    assert res.status_code == 422

    res = await async_client.patch(f"{API}/{a['id']}", json={"is_public": False}, headers=headers)
    assert res.json()["data"]["public_order"] == 0
    for c in (a, b):
        await async_client.patch(f"{API}/{c['id']}", json={"is_public": False}, headers=headers)


@pytest.mark.asyncio
async def test_reading_needs_training_read_and_changing_needs_more(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor(["dashboard.read"])
    assert (await async_client.get(API, headers=headers)).status_code == 403
    headers, _ = await actor(["training.read"])
    assert (await async_client.get(API, headers=headers)).status_code == 200
    with patch(SEND, new=AsyncMock()):
        res = await async_client.post(API, json={"name": "X", "email": _email()}, headers=headers)
    assert res.status_code == 403


def test_the_menu_sits_between_kelola_pelatihan_and_master_data():
    by_path = {m["path"]: m for m in SEED_MENUS}
    coach = by_path["/coaches"]
    assert coach["required_permission"] == "training.read"
    assert by_path["/training"]["order_index"] < coach["order_index"] < by_path["/master-data"]["order_index"]


@pytest.mark.asyncio
async def test_an_admin_account_cannot_be_turned_into_a_coach_here(async_client, test_db, actor, create_test_user, create_role, assign_role):  # noqa: F811
    headers, _ = await actor()
    email = _email()
    other = await create_test_user(email=email, password="Str0ng@Pass1")
    await assign_role(other, await create_role(f"admin-{uuid.uuid4().hex[:6]}"))
    with patch(SEND, new=AsyncMock()):
        res = await async_client.post(API, json={"name": "X", "email": email, "position": "head_coach"}, headers=headers)
    assert res.status_code == 409
    assert "dikelola admin" in res.json()["error"]["message"]
    assert not ({"coach", "head-coach"} & await _roles_of(test_db, other.id))


@pytest.mark.asyncio
async def test_linking_an_account_tells_its_owner_and_is_audited(async_client, test_db, actor, create_test_user):  # noqa: F811
    from app.models.audit import AuditLog
    from app.models.notification import Notification

    headers, _ = await actor()
    email = _email()
    other = await create_test_user(email=email, password="Str0ng@Pass1")
    with patch(SEND, new=AsyncMock()):
        res = await async_client.post(API, json={"name": "X", "email": email, "position": "coach"}, headers=headers)
    assert res.status_code == 201, res.text
    coach_id = res.json()["data"]["coach"]["id"]
    note = (await test_db.execute(select(Notification).where(Notification.user_id == other.id))).scalars().all()
    assert [n.title for n in note] == ["Anda ditambahkan sebagai coach"]
    assert "sebagai Coach oleh" in note[0].message

    log = (await test_db.execute(
        select(AuditLog).where(AuditLog.entity_id == coach_id, AuditLog.action == "create"))).scalar_one()
    assert log.new_value == {"email": email, "position": "coach", "account": "linked"}

    await async_client.patch(f"{API}/{coach_id}", json={"position": "head_coach"}, headers=headers)
    log = (await test_db.execute(
        select(AuditLog).where(AuditLog.entity_id == coach_id, AuditLog.action == "update"))).scalar_one()
    assert (log.old_value, log.new_value) == ({"position": "coach"}, {"position": "head_coach"})


@pytest.mark.asyncio
async def test_coach_audit_never_carries_phone_or_note_values(async_client, test_db, actor):  # noqa: F811
    from app.models.audit import AuditLog

    headers, _ = await actor()
    coach = await _add(async_client, headers)
    res = await async_client.patch(
        f"{API}/{coach['id']}", json={"phone": "081199988", "note": "Catatan rahasia"}, headers=headers
    )
    assert res.status_code == 200, res.text
    log = (await test_db.execute(
        select(AuditLog).where(AuditLog.entity_id == coach["id"], AuditLog.action == "update"))).scalar_one()
    flat = str(log.new_value)
    assert "081199988" not in flat and "Catatan rahasia" not in flat
    assert log.new_value == {"phone": True, "note": True}


# ── Note & asisten (design v6, board 5.4) ───────────────────────────────────


@pytest.mark.asyncio
async def test_note_field_is_saved_and_length_limited(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    coach = await _add(async_client, headers)
    res = await async_client.patch(f"{API}/{coach['id']}", json={"note": "Rajin dan disiplin"}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["note"] == "Rajin dan disiplin"

    res = await async_client.patch(f"{API}/{coach['id']}", json={"note": "x" * 501}, headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_assisted_levels_only_for_assistant_position(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    d = await _seeded(test_db)
    level = d["level"]["Swift"].id
    coach = await _add(async_client, headers)  # default position: coach

    res = await async_client.patch(
        f"{API}/{coach['id']}", json={"assisted_level_ids": [str(level)]}, headers=headers
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "ASSIST_ONLY_FOR_ASSISTANT"

    res = await async_client.patch(
        f"{API}/{coach['id']}",
        json={"position": "assistant", "assisted_level_ids": [str(level)]},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["assisted_level_ids"] == [str(level)]


@pytest.mark.asyncio
async def test_assistant_cannot_hold_a_level_and_losing_the_role_clears_it(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    d = await _seeded(test_db)
    level = d["level"]["Canopus 3"].id
    coach = await _add(async_client, headers)
    await async_client.patch(f"{API}/{coach['id']}", json={"level_ids": [str(level)]}, headers=headers)

    res = await async_client.patch(f"{API}/{coach['id']}", json={"position": "assistant"}, headers=headers)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ASSISTANT_CANNOT_LEAD"

    # Free of a level, becoming an assistant and getting one assisted level works ...
    await async_client.patch(f"{API}/{coach['id']}", json={"level_ids": []}, headers=headers)
    res = await async_client.patch(
        f"{API}/{coach['id']}",
        json={"position": "assistant", "assisted_level_ids": [str(level)]},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["assisted_level_ids"] == [str(level)]

    # ... and leaving the role empties it again, without being asked to.
    res = await async_client.patch(f"{API}/{coach['id']}", json={"position": "coach"}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["assisted_level_ids"] == []


@pytest.mark.asyncio
async def test_position_and_level_ids_combined_in_one_patch(async_client, test_db, actor):  # noqa: F811
    """Reviewer BLOCKING: the 409 check must see the FINAL level set (from
    this same body's level_ids), not the one held before it is applied."""
    headers, _ = await actor()
    d = await _seeded(test_db)
    level = d["level"]["Sirius"].id
    coach = await _add(async_client, headers)
    await async_client.patch(f"{API}/{coach['id']}", json={"level_ids": [str(level)]}, headers=headers)

    # Releasing the level in the SAME body as becoming an assistant: allowed.
    res = await async_client.patch(
        f"{API}/{coach['id']}", json={"position": "assistant", "level_ids": []}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["level_ids"] == []
    assert res.json()["data"]["position"] == "assistant"

    # Demote back to coach and give it the level again, to retest the inverse.
    await async_client.patch(f"{API}/{coach['id']}", json={"position": "coach"}, headers=headers)
    await async_client.patch(f"{API}/{coach['id']}", json={"level_ids": [str(level)]}, headers=headers)

    # Trying to become an assistant while keeping the level in the SAME body: rejected.
    res = await async_client.patch(
        f"{API}/{coach['id']}", json={"position": "assistant", "level_ids": [str(level)]}, headers=headers
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ASSISTANT_CANNOT_LEAD"
    # And the level was not released by the rejected attempt.
    res = await async_client.get(API, headers=headers)
    got = next(c for c in res.json()["data"] if c["id"] == coach["id"])
    assert got["level_ids"] == [str(level)]
    assert got["position"] == "coach"


@pytest.mark.asyncio
async def test_account_lookup_is_case_insensitive(async_client, test_db, actor, create_test_user):  # noqa: F811
    headers, _ = await actor()
    stored = f"MixedCase-{uuid.uuid4().hex[:6]}@Example.com"
    existing = await create_test_user(email=stored, password="***")  # stored exactly as given, mixed case
    with patch(SEND, new=AsyncMock()):
        res = await async_client.post(API, json={"name": "X", "email": stored.lower()}, headers=headers)
    assert res.status_code == 201, res.text
    coach = res.json()["data"]["coach"]
    assert coach["user_id"] == str(existing.id)


@pytest.mark.asyncio
async def test_a_soft_deleted_account_flags_the_coach_card(
    async_client, test_db, actor  # noqa: F811
):
    from datetime import UTC, datetime

    headers, _ = await actor()
    coach = await _add(async_client, headers)
    user = await test_db.get(User, uuid.UUID(coach["user_id"]))
    assert coach["account_deleted"] is False

    # Soft-delete the account after linking: the coach card must say so.
    user.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    await test_db.commit()
    res = await async_client.get(API, headers=headers)
    got = next(c for c in res.json()["data"] if c["id"] == coach["id"])
    assert got["account_deleted"] is True

