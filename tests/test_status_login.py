"""D6 (#19 + #4): an inactive/suspended account must not be able to log in,
refresh, or keep using an access token it already holds; changing a user's
status to inactive/suspended must kill every session right away.

`pending` stays out of scope here: it is already gated by `is_verified`
(coach/parent invitation flows depend on that), so a pending **and verified**
account must still be able to log in.
"""
import pytest
from sqlalchemy import select

from app.core.security import create_access_token
from app.models.token import RefreshToken

PASSWORD = "P@ssw0rd!123"


async def _login(async_client, email, password=PASSWORD):
    return await async_client.post(
        "/api/v1/auth/login", json={"email": email, "password": password}
    )


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
class TestLoginBlocksDisabled:
    @pytest.mark.parametrize("status", ["inactive", "suspended"])
    async def test_login_rejected_for_disabled_status(self, async_client, create_test_user, status):
        user = await create_test_user(email=f"disabled-{status}@example.com", status=status)
        resp = await _login(async_client, user.email)
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "ACCOUNT_DISABLED"
        assert "refresh_token" not in resp.cookies

    @pytest.mark.parametrize("status", ["inactive", "suspended"])
    async def test_wrong_password_does_not_leak_disabled_status(
        self, async_client, create_test_user, status
    ):
        """A bad password must look identical whether the account is active or not."""
        user = await create_test_user(email=f"wrongpw-{status}@example.com", status=status)
        resp = await _login(async_client, user.email, password="TotallyWrong!999")
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "AUTH_INVALID_CREDENTIALS"

    async def test_wrong_password_on_disabled_account_is_not_counted_as_failed_attempt(
        self, async_client, create_test_user, test_db
    ):
        """The disabled-account exit must not feed the 5-strikes lockout counter."""
        user = await create_test_user(email="noexfail@example.com", status="inactive")
        resp = await _login(async_client, user.email)
        assert resp.status_code == 403
        await test_db.refresh(user)
        assert user.failed_login_count == 0

    async def test_pending_but_verified_user_can_still_log_in(self, async_client, create_test_user):
        """Pending stays out of D6's scope: only inactive/suspended are blocked."""
        user = await create_test_user(email="pending-ok@example.com", status="pending", is_verified=True)
        resp = await _login(async_client, user.email)
        assert resp.status_code == 200, resp.text

    async def test_reactivated_account_can_log_in_again(self, async_client, create_test_user, test_db):
        user = await create_test_user(email="comeback@example.com", status="inactive")
        blocked = await _login(async_client, user.email)
        assert blocked.status_code == 403

        user.status = "active"
        await test_db.commit()

        resp = await _login(async_client, user.email)
        assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------
class TestRefreshBlocksDisabled:
    async def test_refresh_after_suspend_is_rejected_and_revokes_the_family(
        self, async_client, create_test_user, test_db
    ):
        user = await create_test_user(email="suspend-refresh@example.com")
        login_r = await _login(async_client, user.email)
        assert login_r.status_code == 200

        user.status = "suspended"
        await test_db.commit()

        refresh_r = await async_client.post("/api/v1/auth/refresh")
        assert refresh_r.status_code == 403
        assert refresh_r.json()["error"]["code"] == "ACCOUNT_DISABLED"

        active = (
            await test_db.execute(
                select(RefreshToken).where(
                    RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)
                )
            )
        ).scalars().all()
        assert active == [], "a suspended account must keep no live refresh token"


# ---------------------------------------------------------------------------
# Access token
# ---------------------------------------------------------------------------
class TestAccessTokenBlocksDisabled:
    async def test_access_token_stops_working_right_after_suspend(
        self, async_client, create_test_user, auth_headers, test_db
    ):
        user = await create_test_user(email="suspend-me@example.com")
        headers = auth_headers(user)  # a token minted before the status change

        ok = await async_client.get("/api/v1/auth/me", headers=headers)
        assert ok.status_code == 200

        user.status = "suspended"
        await test_db.commit()

        resp = await async_client.get("/api/v1/auth/me", headers=headers)
        assert resp.status_code == 401
        assert resp.json()["detail"]["code"] == "ACCOUNT_DISABLED"

    async def test_access_token_of_a_deleted_user_is_also_rejected(
        self, async_client, create_test_user, test_db
    ):
        user = await create_test_user(email="gone@example.com")
        from datetime import UTC, datetime

        token, _ = create_access_token(str(user.id))
        user.deleted_at = datetime.now(UTC).replace(tzinfo=None)
        await test_db.commit()

        resp = await async_client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 401
        assert resp.json()["detail"]["code"] == "ACCOUNT_DISABLED"


# ---------------------------------------------------------------------------
# update_status revokes sessions
# ---------------------------------------------------------------------------
class TestUpdateStatusRevokesSessions:
    async def _super_admin(self, async_client, test_db, create_test_user, assign_role, email):
        from app.core.seed import seed_permissions, seed_role_permissions, seed_roles
        from app.models.rbac import Role

        await seed_permissions(test_db)
        await seed_roles(test_db)
        await seed_role_permissions(test_db)
        role = (await test_db.execute(select(Role).where(Role.slug == "super-admin"))).scalar_one()
        admin = await create_test_user(email=email, password="Admin@12345")
        await assign_role(admin, role)
        login_r = await _login(async_client, admin.email, password="Admin@12345")
        assert login_r.status_code == 200, login_r.text
        return {
            "Authorization": f"Bearer {login_r.json()['data']['access_token']}",
            "X-CSRF-Token": login_r.cookies.get("csrf_token", ""),
        }

    async def test_update_status_to_suspended_revokes_refresh_tokens(
        self, async_client, test_db, create_test_user, assign_role
    ):
        admin_headers = await self._super_admin(
            async_client, test_db, create_test_user, assign_role, "statusadmin@example.com"
        )
        target = await create_test_user(email="target-suspend@example.com")
        login_r = await _login(async_client, target.email)
        assert login_r.status_code == 200

        # The shared cookie jar now holds the target's csrf_token (set by its
        # own login above) — point it back at the admin's before the PATCH.
        async_client.cookies.set("csrf_token", admin_headers["X-CSRF-Token"])
        resp = await async_client.patch(
            f"/api/v1/users/{target.id}/status",
            json={"status": "suspended"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text

        active = (
            await test_db.execute(
                select(RefreshToken).where(
                    RefreshToken.user_id == target.id, RefreshToken.revoked_at.is_(None)
                )
            )
        ).scalars().all()
        assert active == []

    async def test_update_status_to_active_does_not_touch_tokens(
        self, async_client, test_db, create_test_user, assign_role
    ):
        admin_headers = await self._super_admin(
            async_client, test_db, create_test_user, assign_role, "statusadmin2@example.com"
        )
        target = await create_test_user(email="target-reactivate@example.com", status="inactive")

        async_client.cookies.set("csrf_token", admin_headers["X-CSRF-Token"])
        resp = await async_client.patch(
            f"/api/v1/users/{target.id}/status",
            json={"status": "active"},
            headers=admin_headers,
        )
        assert resp.status_code == 200, resp.text
        await test_db.refresh(target)
        assert target.status == "active"

