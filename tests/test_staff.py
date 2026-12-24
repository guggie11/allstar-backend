"""Pegawai (design v6, board 5.4)."""
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.coach import CoachProfile
from app.models.rbac import Role, UserRole
from app.models.registration import RegistrantProfile
from app.models.staff import StaffMember
from app.models.user import User, UserInvitation
from tests.test_training import actor  # noqa: F401  (fixture)

API = "/api/v1/training/staff"
SEND = "app.api.v1.training.router.send_invitation_email"


def _email():
    return f"staff-{uuid.uuid4().hex[:8]}@example.com"


async def _roles_of(test_db, user_id):
    rows = await test_db.execute(
        select(Role.slug).join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == user_id)
    )
    return set(rows.scalars())


async def _add(async_client, headers, **extra):
    body = {"name": f"Pegawai {uuid.uuid4().hex[:4]}", "job": "admin_ops", **extra}
    with patch(SEND, new=AsyncMock()):
        res = await async_client.post(API, json=body, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()["data"]


@pytest.mark.asyncio
async def test_crud_staff(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    created = await _add(
        async_client, headers,
        duties="Rekap kehadiran", phone="0812", work_hours="Sen–Sab · 09.00–17.00",
        joined_year=2024, note="Rajin",
    )
    assert (created["job"], created["status"], created["duties"]) == ("admin_ops", "active", "Rekap kehadiran")
    assert created["account"] is None and created["documents"] == []

    res = await async_client.patch(
        f"{API}/{created['id']}", json={"status": "leave", "job": "cleaning"}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert (res.json()["data"]["status"], res.json()["data"]["job"]) == ("leave", "cleaning")

    res = await async_client.get(API, headers=headers)
    assert created["id"] in {s["id"] for s in res.json()["data"]}

    res = await async_client.delete(f"{API}/{created['id']}", headers=headers)
    assert res.status_code == 200, res.text
    assert await test_db.get(StaffMember, uuid.UUID(created["id"])) is None


@pytest.mark.asyncio
async def test_validation_enum_and_length(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    res = await async_client.post(API, json={"name": "X", "job": "manager"}, headers=headers)
    assert res.status_code == 422

    res = await async_client.post(API, json={"name": "X", "job": "admin_ops", "status": "fired"}, headers=headers)
    assert res.status_code == 422

    res = await async_client.post(API, json={"name": "X" * 101, "job": "admin_ops"}, headers=headers)
    assert res.status_code == 422

    created = await _add(async_client, headers)
    res = await async_client.patch(f"{API}/{created['id']}", json={"duties": "D" * 201}, headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_account_link_every_error_case_and_unlink(
    async_client, test_db, actor, create_test_user  # noqa: F811
):
    headers, _ = await actor()

    # New email, no account yet -> account created (pending) + invited, like Coach
    new_email = _email()
    sent = AsyncMock()
    with patch(SEND, new=sent):
        res = await async_client.post(
            API, json={"name": "Desi Rahma Wulandari", "job": "admin_ops", "account_email": new_email},
            headers=headers,
        )
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert data["account"]["email"] == new_email
    assert data["account"]["account_status"] == "pending"
    assert data["invite_sent"] is True and data["invite_link"] is None
    sent.assert_awaited_once()
    assert sent.await_args.args[0] == new_email
    new_user = (await test_db.execute(select(User).where(User.email == new_email))).scalar_one()
    assert new_user.password_hash is None and new_user.is_verified is False
    assert await _roles_of(test_db, new_user.id) == {"user"}
    assert (await test_db.execute(select(UserInvitation).where(UserInvitation.user_id == new_user.id))).first()

    # ACCOUNT_IS_REGISTRANT
    reg_email = _email()
    reg_user = await create_test_user(email=reg_email, password="***")
    test_db.add(RegistrantProfile(user_id=reg_user.id, kind="self", phone="0812"))
    await test_db.commit()
    res = await async_client.post(
        API, json={"name": "X", "job": "admin_ops", "account_email": reg_email}, headers=headers
    )
    assert res.status_code == 422 and res.json()["error"]["code"] == "ACCOUNT_IS_REGISTRANT"

    # account already a coach -> ACCOUNT_TAKEN (409)
    coach_email = _email()
    coach_user = await create_test_user(email=coach_email, password="***")
    test_db.add(CoachProfile(id=uuid.uuid4(), user_id=coach_user.id, position="coach", status="active"))
    await test_db.commit()
    res = await async_client.post(
        API, json={"name": "X", "job": "admin_ops", "account_email": coach_email}, headers=headers
    )
    assert res.status_code == 409 and res.json()["error"]["code"] == "ACCOUNT_TAKEN"

    # Successful link
    plain_email = _email()
    plain_user = await create_test_user(email=plain_email, password="***")
    created = await _add(async_client, headers, account_email=plain_email)
    assert created["account"]["email"] == plain_email
    assert created["account"]["user_id"] == str(plain_user.id)
    assert created["invite_sent"] is None and created["invite_link"] is None

    # account already tied to that other staff -> ACCOUNT_TAKEN
    res = await async_client.post(
        API, json={"name": "Y", "job": "admin_ops", "account_email": plain_email}, headers=headers
    )
    assert res.status_code == 409 and res.json()["error"]["code"] == "ACCOUNT_TAKEN"

    # Unlink with ""
    res = await async_client.patch(f"{API}/{created['id']}", json={"account_email": ""}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["account"] is None


@pytest.mark.asyncio
async def test_documents_add_and_delete(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    created = await _add(async_client, headers)
    res = await async_client.post(
        f"{API}/{created['id']}/documents", json={"name": "KTP", "valid_until": "2027-01-01"}, headers=headers
    )
    assert res.status_code == 201, res.text
    doc = res.json()["data"]["documents"][0]
    assert (doc["name"], doc["valid_until"]) == ("KTP", "2027-01-01")

    res = await async_client.delete(f"{API}/{created['id']}/documents/{doc['id']}", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["documents"] == []


@pytest.mark.asyncio
async def test_reading_needs_training_read_and_writing_needs_more(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor(["dashboard.read"])
    assert (await async_client.get(API, headers=headers)).status_code == 403
    headers, _ = await actor(["training.read"])
    assert (await async_client.get(API, headers=headers)).status_code == 200
    res = await async_client.post(API, json={"name": "X", "job": "admin_ops"}, headers=headers)
    assert res.status_code == 403


@pytest.mark.asyncio
async def test_audit_never_carries_phone_or_note_values(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    created = await _add(async_client, headers, phone="0812345", note="Rahasia dapur")
    log = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.entity_id == created["id"], AuditLog.action == "create")
        )
    ).scalar_one()
    flat = str(log.new_value)
    assert "0812345" not in flat and "Rahasia dapur" not in flat

    res = await async_client.patch(
        f"{API}/{created['id']}", json={"phone": "0899999", "note": "Catatan baru"}, headers=headers
    )
    assert res.status_code == 200, res.text
    log = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.entity_id == created["id"], AuditLog.action == "update")
        )
    ).scalar_one()
    flat = str(log.new_value)
    assert "0899999" not in flat and "Catatan baru" not in flat
    assert log.new_value == {"phone": True, "note": True}


def test_menu_relabeled_to_coach_and_pegawai():
    from app.core.seed import SEED_MENUS

    by_path = {m["path"]: m for m in SEED_MENUS}
    assert by_path["/coaches"]["label"] == "Coach & pegawai"


@pytest.mark.asyncio
async def test_account_lookup_is_case_insensitive(async_client, test_db, actor, create_test_user):  # noqa: F811
    headers, _ = await actor()
    stored = f"MixedCase-{uuid.uuid4().hex[:6]}@Example.com"
    existing = await create_test_user(email=stored, password="***")  # stored exactly as given, mixed case
    created = await _add(async_client, headers, account_email=stored.lower())
    assert created["account"]["user_id"] == str(existing.id)


@pytest.mark.asyncio
async def test_account_email_format_is_validated(async_client, test_db, actor):  # noqa: F811
    headers, _ = await actor()
    res = await async_client.post(
        API, json={"name": "X", "job": "admin_ops", "account_email": "not-an-email"}, headers=headers
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert res.json()["error"]["message"] == "Format email tidak valid"

    # "" still means unlink, never a format error.
    created = await _add(async_client, headers)
    res = await async_client.patch(f"{API}/{created['id']}", json={"account_email": ""}, headers=headers)
    assert res.status_code == 200, res.text


@pytest.mark.asyncio
async def test_relinking_the_staffs_own_current_account_is_a_no_op(
    async_client, test_db, actor, create_test_user  # noqa: F811
):
    headers, _ = await actor()
    email = _email()
    user = await create_test_user(email=email, password="***")
    created = await _add(async_client, headers, account_email=email)
    assert created["account"]["user_id"] == str(user.id)

    res = await async_client.patch(f"{API}/{created['id']}", json={"account_email": email}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["account"]["user_id"] == str(user.id)


@pytest.mark.asyncio
async def test_a_soft_deleted_account_cannot_be_linked_and_flags_existing_links(
    async_client, test_db, actor, create_test_user  # noqa: F811
):
    from datetime import UTC, datetime

    headers, _ = await actor()
    email = _email()
    user = await create_test_user(email=email, password="***")
    created = await _add(async_client, headers, account_email=email)
    assert created["account"]["deleted"] is False

    user.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    await test_db.commit()

    # The card for a link made before the deletion must say so.
    res = await async_client.get(API, headers=headers)
    got = next(s for s in res.json()["data"] if s["id"] == created["id"])
    assert got["account"]["deleted"] is True

    # And a soft-deleted account cannot be (re)linked to anyone.
    other = await _add(async_client, headers)
    res = await async_client.patch(
        f"{API}/{other['id']}", json={"account_email": email}, headers=headers
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"
