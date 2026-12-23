"""Akun terhapus (issue #36): deleting a user cleans up coach & staff.

Deleting a user soft-deletes the account; it must also stop their coach
profile showing on the public landing page (and let the remaining public
coaches close ranks), unlink any staff_members row pointing at them, and
guard the two endpoints that could republish a deleted coach.
"""
import importlib.util
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from app.core.seed import seed_permissions, seed_role_permissions, seed_roles
from app.models.audit import AuditLog
from app.models.coach import CoachProfile
from app.models.rbac import Role
from app.models.staff import StaffMember
from app.models.user import User

COACH_API = "/api/v1/training/coach-profiles"
USERS_API = "/api/v1/users"
STAFF_API = "/api/v1/training/staff"
SEND = "app.api.v1.training.router.send_invitation_email"
PASSWORD = "Admin@12345"


async def _admin(async_client, test_db, create_test_user, assign_role, email):
    """A super-admin login: has every permission, including users.delete."""
    await seed_permissions(test_db)
    await seed_roles(test_db)
    await seed_role_permissions(test_db)
    role = (await test_db.execute(select(Role).where(Role.slug == "super-admin"))).scalar_one()
    user = await create_test_user(email=email, password=PASSWORD)
    await assign_role(user, role)
    res = await async_client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    headers = {
        "Authorization": f"Bearer {res.json()['data']['access_token']}",
        "X-CSRF-Token": res.cookies.get("csrf_token", ""),
    }
    return user, headers


def _email():
    return f"akun-{uuid.uuid4().hex[:8]}@example.com"


async def _add_coach(async_client, headers, **extra):
    body = {"name": f"Coach {uuid.uuid4().hex[:4]}", "email": _email(), **extra}
    with patch(SEND, new=AsyncMock()):
        res = await async_client.post(COACH_API, json=body, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()["data"]["coach"]


async def _publish(async_client, headers, coach_id):
    res = await async_client.patch(f"{COACH_API}/{coach_id}", json={"is_public": True}, headers=headers)
    assert res.status_code == 200, res.text
    return res.json()["data"]


async def _clear_public(async_client, headers):
    """Start from no public coaches so order assertions cover exactly ours."""
    for c in (await async_client.get(COACH_API, headers=headers)).json()["data"]:
        if c["is_public"]:
            await async_client.patch(f"{COACH_API}/{c['id']}", json={"is_public": False}, headers=headers)


@pytest.mark.asyncio
async def test_deleting_a_public_coach_hides_them_and_renumbers_the_rest(
    async_client, test_db, create_test_user, assign_role
):
    _, headers = await _admin(async_client, test_db, create_test_user, assign_role, _email())
    await _clear_public(async_client, headers)
    a = await _add_coach(async_client, headers)
    b = await _add_coach(async_client, headers)
    c = await _add_coach(async_client, headers)
    for coach in (a, b, c):
        await _publish(async_client, headers, coach["id"])

    res = await async_client.delete(f"{USERS_API}/{b['user_id']}", headers=headers)
    assert res.status_code == 200, res.text

    row_b = (
        await test_db.execute(select(CoachProfile).where(CoachProfile.id == uuid.UUID(b["id"])))
    ).scalar_one()
    assert (row_b.is_public, row_b.public_order) == (False, 0)

    listed = {c["id"]: c for c in (await async_client.get(COACH_API, headers=headers)).json()["data"]}
    # A and C are still public, renumbered 1..2 with their relative order kept.
    orders = sorted(
        (listed[a["id"]]["public_order"], listed[c["id"]]["public_order"])
    )
    assert orders == [1, 2]
    assert listed[a["id"]]["public_order"] < listed[c["id"]]["public_order"]
    assert listed[b["id"]]["is_public"] is False

    log = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.entity_id == b["user_id"], AuditLog.action == "delete")
        )
    ).scalar_one()
    assert log.new_value == {"coach_hidden": True, "staff_unlinked": 0}


@pytest.mark.asyncio
async def test_deleting_a_user_unlinks_their_staff_record(
    async_client, test_db, create_test_user, assign_role
):
    _, headers = await _admin(async_client, test_db, create_test_user, assign_role, _email())
    linked_email = _email()
    linked = await create_test_user(email=linked_email)
    res = await async_client.post(
        STAFF_API,
        json={"name": "Dedi", "job": "admin_ops", "account_email": linked_email},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    staff_id = res.json()["data"]["id"]

    res = await async_client.delete(f"{USERS_API}/{linked.id}", headers=headers)
    assert res.status_code == 200, res.text

    staff = (
        await test_db.execute(select(StaffMember).where(StaffMember.id == uuid.UUID(staff_id)))
    ).scalar_one()
    assert staff.user_id is None  # the pegawai record stays, now "tanpa akun"

    log = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.entity_id == str(linked.id), AuditLog.action == "delete")
        )
    ).scalar_one()
    assert log.new_value == {"coach_hidden": False, "staff_unlinked": 1}


@pytest.mark.asyncio
async def test_a_deleted_coach_account_cannot_be_republished(
    async_client, test_db, create_test_user, assign_role
):
    from datetime import UTC, datetime

    _, headers = await _admin(async_client, test_db, create_test_user, assign_role, _email())
    await _clear_public(async_client, headers)
    coach = await _add_coach(async_client, headers)
    user = await test_db.get(User, uuid.UUID(coach["user_id"]))
    user.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    await test_db.commit()

    res = await async_client.patch(f"{COACH_API}/{coach['id']}", json={"is_public": True}, headers=headers)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "COACH_ACCOUNT_DELETED"
    assert "sudah dihapus" in res.json()["error"]["message"]

    # And the same account cannot sneak back in through public-order either,
    # should it already be marked public by some other path.
    row = (
        await test_db.execute(select(CoachProfile).where(CoachProfile.id == uuid.UUID(coach["id"])))
    ).scalar_one()
    row.is_public = True
    row.public_order = 1
    await test_db.commit()

    res = await async_client.put(
        f"{COACH_API}/public-order", json={"coach_ids": [coach["id"]]}, headers=headers
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "COACH_ACCOUNT_DELETED"

    # Clean up so this profile doesn't leak into other tests' public-order checks.
    row.is_public = False
    row.public_order = 0
    await test_db.commit()


# ---------------------------------------------------------------------------
# Data migration 6692c3d6f720 (applies the same cleanup to accounts already
# deleted before this fix existed, e.g. dev's "Kresna").
# ---------------------------------------------------------------------------


def _migration_module():
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic" / "versions" / "6692c3d6f720_akun_terhapus_cleanup.py"
    )
    spec = importlib.util.spec_from_file_location("akun_terhapus_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _run_migration_upgrade(test_db):
    migration = _migration_module()
    conn = await test_db.connection()

    def _apply(sync_conn):
        ctx = MigrationContext.configure(sync_conn)
        with Operations.context(ctx):
            migration.upgrade()

    await conn.run_sync(_apply)
    await test_db.commit()


@pytest.mark.asyncio
async def test_migration_cleans_up_accounts_deleted_before_the_fix(
    async_client, test_db, create_test_user, assign_role
):
    from datetime import UTC, datetime

    _, headers = await _admin(async_client, test_db, create_test_user, assign_role, _email())
    await _clear_public(async_client, headers)
    kept = await _add_coach(async_client, headers)
    stale = await _add_coach(async_client, headers)
    for coach in (kept, stale):
        await _publish(async_client, headers, coach["id"])

    linked_email = _email()
    linked = await create_test_user(email=linked_email)
    res = await async_client.post(
        STAFF_API, json={"name": "Wati", "job": "social_media", "account_email": linked_email}, headers=headers
    )
    assert res.status_code == 201, res.text
    staff_id = res.json()["data"]["id"]

    # Simulate accounts that were soft-deleted before this fix shipped: the
    # column is set directly, bypassing delete_user entirely.
    stale_user = await test_db.get(User, uuid.UUID(stale["user_id"]))
    stale_user.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    linked.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    await test_db.commit()

    await _run_migration_upgrade(test_db)

    stale_row = (
        await test_db.execute(select(CoachProfile).where(CoachProfile.id == uuid.UUID(stale["id"])))
    ).scalar_one()
    assert (stale_row.is_public, stale_row.public_order) == (False, 0)
    kept_row = (
        await test_db.execute(select(CoachProfile).where(CoachProfile.id == uuid.UUID(kept["id"])))
    ).scalar_one()
    assert (kept_row.is_public, kept_row.public_order) == (True, 1)

    staff = (await test_db.execute(select(StaffMember).where(StaffMember.id == uuid.UUID(staff_id)))).scalar_one()
    assert staff.user_id is None

    # Idempotent: running it again changes nothing further.
    await _run_migration_upgrade(test_db)
    test_db.expire_all()
    stale_row = (
        await test_db.execute(select(CoachProfile).where(CoachProfile.id == uuid.UUID(stale["id"])))
    ).scalar_one()
    kept_row = (
        await test_db.execute(select(CoachProfile).where(CoachProfile.id == uuid.UUID(kept["id"])))
    ).scalar_one()
    assert (stale_row.is_public, stale_row.public_order) == (False, 0)
    assert (kept_row.is_public, kept_row.public_order) == (True, 1)

    # Clean up so the leftover public coach doesn't leak into other tests.
    kept_row.is_public = False
    kept_row.public_order = 0
    await test_db.commit()
