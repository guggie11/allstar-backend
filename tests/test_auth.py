"""S-075 — Unit tests for auth endpoints."""
from datetime import UTC, datetime, timedelta

import pytest


# ---------------------------------------------------------------------------
# Register
# ---------------------------------------------------------------------------
class TestRegister:
    @pytest.fixture(autouse=True)
    def _open_registration(self, monkeypatch):
        from app.core.config import settings
        monkeypatch.setattr(settings, "ALLOW_REGISTRATION", True)

    async def test_register_success(self, async_client, test_db):
        resp = await async_client.post(
            "/api/v1/auth/register",
            json={"name": "Alice", "email": "alice@example.com", "password": "P@ssw0rd!123"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["data"]["email"] == "alice@example.com"

    async def test_register_duplicate_email(self, async_client, test_db):
        payload = {"name": "Bob", "email": "bob@example.com", "password": "P@ssw0rd!123"}
        r1 = await async_client.post("/api/v1/auth/register", json=payload)
        assert r1.status_code == 200
        r2 = await async_client.post("/api/v1/auth/register", json=payload)
        assert r2.status_code == 409

    async def test_register_weak_password(self, async_client, test_db):
        resp = await async_client.post(
            "/api/v1/auth/register",
            json={"name": "Carol", "email": "carol@example.com", "password": "weak"},
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
class TestLogin:
    async def test_login_success(self, async_client, create_test_user):
        user = await create_test_user(email="loginok@example.com", password="P@ssw0rd!123")
        resp = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "P@ssw0rd!123"},
        )
        assert resp.status_code == 200
        assert "access_token" in resp.json()["data"]

    async def test_login_wrong_password(self, async_client, create_test_user):
        user = await create_test_user(email="wrong@example.com", password="P@ssw0rd!123")
        resp = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "WrongPass!999"},
        )
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "AUTH_INVALID_CREDENTIALS"

    async def test_login_unverified(self, async_client, create_test_user):
        user = await create_test_user(
            email="unverified@example.com",
            password="P@ssw0rd!123",
            is_verified=False,
            status="pending",
        )
        resp = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "P@ssw0rd!123"},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "AUTH_EMAIL_NOT_VERIFIED"

    async def test_login_account_locked(self, async_client, create_test_user):
        locked_until = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=10)
        user = await create_test_user(
            email="locked@example.com",
            password="P@ssw0rd!123",
            locked_until=locked_until,
        )
        resp = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "P@ssw0rd!123"},
        )
        assert resp.status_code == 423
        assert resp.json()["error"]["code"] == "AUTH_ACCOUNT_LOCKED"


# ---------------------------------------------------------------------------
# Lockout
# ---------------------------------------------------------------------------
class TestLockout:
    async def test_lockout_after_5_failures(self, async_client, create_test_user):
        user = await create_test_user(email="lockme@example.com", password="P@ssw0rd!123")
        # 5 failed attempts
        for _ in range(5):
            r = await async_client.post(
                "/api/v1/auth/login",
                json={"email": user.email, "password": "WrongPass!999"},
            )
            assert r.status_code == 401

        # 6th attempt — account should be locked
        r6 = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "P@ssw0rd!123"},
        )
        assert r6.status_code == 423
        assert r6.json()["error"]["code"] == "AUTH_ACCOUNT_LOCKED"


# ---------------------------------------------------------------------------
# Logout
# ---------------------------------------------------------------------------
class TestLogout:
    async def test_logout_success(self, async_client, create_test_user, auth_headers):
        user = await create_test_user(email="logout@example.com", password="P@ssw0rd!123")
        # Login first to get cookie + csrf_token
        login_r = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "P@ssw0rd!123"},
        )
        assert login_r.status_code == 200
        csrf_token = login_r.cookies.get("csrf_token", "")
        headers = {**auth_headers(user), "X-CSRF-Token": csrf_token}
        resp = await async_client.post("/api/v1/auth/logout", headers=headers)
        assert resp.status_code == 200

    async def test_logout_blacklists_token(self, async_client, create_test_user, auth_headers):
        user = await create_test_user(email="blacklist@example.com", password="P@ssw0rd!123")
        login_r = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "P@ssw0rd!123"},
        )
        assert login_r.status_code == 200
        token = login_r.json()["data"]["access_token"]
        csrf_token = login_r.cookies.get("csrf_token", "")
        bearer = {"Authorization": f"Bearer {token}", "X-CSRF-Token": csrf_token}

        # Logout
        logout_r = await async_client.post("/api/v1/auth/logout", headers=bearer)
        assert logout_r.status_code == 200

        # Use old token — should be 401
        me_r = await async_client.get("/api/v1/auth/me", headers=bearer)
        assert me_r.status_code == 401


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------
class TestRefresh:
    async def test_refresh_success(self, async_client, create_test_user):
        user = await create_test_user(email="refresh@example.com", password="P@ssw0rd!123")
        login_r = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "P@ssw0rd!123"},
        )
        assert login_r.status_code == 200
        # Cookie is set automatically by httpx
        refresh_r = await async_client.post("/api/v1/auth/refresh")
        assert refresh_r.status_code == 200
        assert "access_token" in refresh_r.json()["data"]

    async def test_refresh_reuse(self, async_client, create_test_user):
        user = await create_test_user(email="reuse@example.com", password="P@ssw0rd!123")
        login_r = await async_client.post(
            "/api/v1/auth/login",
            json={"email": user.email, "password": "P@ssw0rd!123"},
        )
        assert login_r.status_code == 200

        # First refresh — success
        r1 = await async_client.post("/api/v1/auth/refresh")
        assert r1.status_code == 200

        # Use the ORIGINAL refresh token again — simulate reuse by sending it manually
        # The cookie was replaced after first refresh; grab original from login
        original_rt = login_r.cookies.get("refresh_token")
        if not original_rt:
            pytest.skip("No refresh_token cookie returned by login")

        r2 = await async_client.post(
            "/api/v1/auth/refresh",
            cookies={"refresh_token": original_rt},
        )
        # Should be 401 (revoked) — all sessions invalidated
        assert r2.status_code == 401


# ---------------------------------------------------------------------------
# Me
# ---------------------------------------------------------------------------
class TestMe:
    async def test_me_authenticated(self, async_client, create_test_user, auth_headers):
        user = await create_test_user(email="me@example.com", password="P@ssw0rd!123")
        resp = await async_client.get("/api/v1/auth/me", headers=auth_headers(user))
        assert resp.status_code == 200
        assert resp.json()["data"]["email"] == user.email

    async def test_me_unauthenticated(self, async_client):
        resp = await async_client.get("/api/v1/auth/me")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Accept Invitation
# ---------------------------------------------------------------------------
class TestAcceptInvitation:
    async def _create_pending_user_with_invitation(self, test_db):
        """Helper: create pending user + valid invitation, return (user, raw_token)."""
        import os
        import uuid
        from datetime import UTC, datetime, timedelta
        from hashlib import sha256

        from app.models.user import User, UserInvitation

        user = User(
            id=uuid.uuid4(),
            name="Invited User",
            email=f"invited-{uuid.uuid4().hex[:8]}@example.com",
            password_hash=None,
            status="pending",
            is_verified=False,
        )
        test_db.add(user)
        await test_db.flush()

        raw_token = os.urandom(32).hex()
        token_hash = sha256(raw_token.encode()).hexdigest()
        invitation = UserInvitation(
            id=uuid.uuid4(),
            user_id=user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
        )
        test_db.add(invitation)
        await test_db.commit()
        await test_db.refresh(user)
        return user, raw_token

    async def test_accept_invitation_success(self, async_client, test_db):
        user, raw_token = await self._create_pending_user_with_invitation(test_db)
        resp = await async_client.post(
            "/api/v1/auth/accept-invitation",
            json={"token": raw_token, "password": "NewP@ss123!"},
        )
        assert resp.status_code == 200
        assert resp.json()["message"] == "Password berhasil dibuat, silakan login"

        # Verify user is now active + verified
        from sqlalchemy import select

        from app.models.user import User
        result = await test_db.execute(select(User).where(User.id == user.id))
        updated = result.scalar_one()
        assert updated.status == "active"
        assert updated.is_verified is True
        assert updated.password_hash is not None

    async def test_accept_invitation_disabled_account_is_refused(self, async_client, test_db):
        """Reviewer finding: an admin disabled the account after the invite

        was sent — refuse before the password/activation change, invitation
        stays unused.
        """
        user, raw_token = await self._create_pending_user_with_invitation(test_db)
        user.status = "inactive"
        await test_db.commit()

        resp = await async_client.post(
            "/api/v1/auth/accept-invitation",
            json={"token": raw_token, "password": "NewP@ss123!"},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "ACCOUNT_DISABLED"

        from sqlalchemy import select

        from app.models.user import User, UserInvitation
        updated = (await test_db.execute(select(User).where(User.id == user.id))).scalar_one()
        assert updated.status == "inactive"
        assert updated.password_hash is None
        inv = (await test_db.execute(
            select(UserInvitation).where(UserInvitation.user_id == user.id)
        )).scalar_one()
        assert inv.used_at is None

    async def test_sabotage_skip_the_account_disabled_check_would_let_it_through(
        self, async_client, test_db, monkeypatch
    ):
        """If accept_invitation stopped checking user.status, a disabled

        account could still set a new password and become active — the test
        above (test_accept_invitation_disabled_account_is_refused) is what
        would catch it.
        """
        from app.api.v1.auth import service as auth_service

        user, raw_token = await self._create_pending_user_with_invitation(test_db)
        user.status = "inactive"
        await test_db.commit()

        monkeypatch.setattr(auth_service, "_reject_if_account_disabled", lambda u: None)
        resp = await async_client.post(
            "/api/v1/auth/accept-invitation",
            json={"token": raw_token, "password": "NewP@ss123!"},
        )
        assert resp.status_code == 200, "sabotage should have let a disabled account through"

    async def test_accept_invitation_invalid_token(self, async_client, test_db):
        resp = await async_client.post(
            "/api/v1/auth/accept-invitation",
            json={"token": "invalidtoken123", "password": "NewP@ss123!"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "AUTH_INVALID_INVITATION_TOKEN"

    async def test_accept_invitation_expired_token(self, async_client, test_db):
        import os
        import uuid
        from datetime import UTC, datetime, timedelta
        from hashlib import sha256

        from app.models.user import User, UserInvitation

        user = User(
            id=uuid.uuid4(),
            name="Expired User",
            email=f"expired-{uuid.uuid4().hex[:8]}@example.com",
            password_hash=None,
            status="pending",
            is_verified=False,
        )
        test_db.add(user)
        await test_db.flush()

        raw_token = os.urandom(32).hex()
        token_hash = sha256(raw_token.encode()).hexdigest()
        # Expired 1 hour ago
        invitation = UserInvitation(
            id=uuid.uuid4(),
            user_id=user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1),
        )
        test_db.add(invitation)
        await test_db.commit()

        resp = await async_client.post(
            "/api/v1/auth/accept-invitation",
            json={"token": raw_token, "password": "NewP@ss123!"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "AUTH_INVITATION_EXPIRED"

    async def test_accept_invitation_used_token(self, async_client, test_db):
        user, raw_token = await self._create_pending_user_with_invitation(test_db)
        # First use
        r1 = await async_client.post(
            "/api/v1/auth/accept-invitation",
            json={"token": raw_token, "password": "NewP@ss123!"},
        )
        assert r1.status_code == 200
        # Second use — token already consumed
        r2 = await async_client.post(
            "/api/v1/auth/accept-invitation",
            json={"token": raw_token, "password": "AnotherP@ss456!"},
        )
        assert r2.status_code == 400
        assert r2.json()["error"]["code"] == "AUTH_INVALID_INVITATION_TOKEN"

    async def test_accept_invitation_weak_password(self, async_client, test_db):
        user, raw_token = await self._create_pending_user_with_invitation(test_db)
        resp = await async_client.post(
            "/api/v1/auth/accept-invitation",
            json={"token": raw_token, "password": "weak"},
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# GET /auth/invitations/lookup (polesan-undangan §3)
# ---------------------------------------------------------------------------
class TestUserInvitationLookup:
    async def _create_pending_user_with_invitation(self, test_db):
        """Same helper shape as TestAcceptInvitation, duplicated here so this

        class stays self-contained if either is moved later.
        """
        import os
        import uuid
        from datetime import UTC, datetime, timedelta
        from hashlib import sha256

        from app.models.user import User, UserInvitation

        user = User(
            id=uuid.uuid4(),
            name="Coach Budi",
            email=f"coach-{uuid.uuid4().hex[:8]}@example.com",
            password_hash=None,
            status="pending",
            is_verified=False,
        )
        test_db.add(user)
        await test_db.flush()

        raw_token = os.urandom(32).hex()
        token_hash = sha256(raw_token.encode()).hexdigest()
        invitation = UserInvitation(
            id=uuid.uuid4(),
            user_id=user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
        )
        test_db.add(invitation)
        await test_db.commit()
        await test_db.refresh(user)
        return user, raw_token, invitation

    async def test_lookup_valid_invitation(self, async_client, test_db):
        user, raw_token, invitation = await self._create_pending_user_with_invitation(test_db)
        resp = await async_client.get(
            "/api/v1/auth/invitations/lookup", params={"token": raw_token}
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["email"] == user.email
        assert data["name"] == user.name
        assert "expires_at" in data
        # Token itself must never be echoed back.
        assert raw_token not in resp.text

    async def test_lookup_used_invitation_is_invalid(self, async_client, test_db):
        user, raw_token, invitation = await self._create_pending_user_with_invitation(test_db)
        invitation.used_at = invitation.expires_at  # any non-null timestamp marks it used
        await test_db.commit()

        resp = await async_client.get(
            "/api/v1/auth/invitations/lookup", params={"token": raw_token}
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "AUTH_INVALID_INVITATION_TOKEN"

    async def test_lookup_disabled_account_reveals_nothing(self, async_client, test_db):
        user, raw_token, _invitation = await self._create_pending_user_with_invitation(test_db)
        user.status = "inactive"  # admin disabled the account before it was accepted
        await test_db.commit()

        resp = await async_client.get(
            "/api/v1/auth/invitations/lookup", params={"token": raw_token}
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["error"]["code"] == "AUTH_INVALID_INVITATION_TOKEN"
        assert user.email not in resp.text and user.name not in resp.text

    async def test_lookup_expired_invitation(self, async_client, test_db):
        import os
        import uuid
        from datetime import UTC, datetime, timedelta
        from hashlib import sha256

        from app.models.user import User, UserInvitation

        user = User(
            id=uuid.uuid4(),
            name="Coach Expired",
            email=f"coach-expired-{uuid.uuid4().hex[:8]}@example.com",
            password_hash=None,
            status="pending",
            is_verified=False,
        )
        test_db.add(user)
        await test_db.flush()

        raw_token = os.urandom(32).hex()
        token_hash = sha256(raw_token.encode()).hexdigest()
        invitation = UserInvitation(
            id=uuid.uuid4(),
            user_id=user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1),
        )
        test_db.add(invitation)
        await test_db.commit()

        resp = await async_client.get(
            "/api/v1/auth/invitations/lookup", params={"token": raw_token}
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "AUTH_INVITATION_EXPIRED"

    async def test_lookup_unknown_token(self, async_client, test_db):
        resp = await async_client.get(
            "/api/v1/auth/invitations/lookup", params={"token": "nosuchtoken123"}
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "AUTH_INVALID_INVITATION_TOKEN"

    async def test_lookup_rate_limited(self, async_client, test_db, monkeypatch):
        """30/minute like family's equivalent public lookup (one shared limiter)."""
        import app.api.v1.auth.router as auth_router_module

        original_enabled = auth_router_module.limiter.enabled
        auth_router_module.limiter.enabled = True
        try:
            responses = [
                await async_client.get(
                    "/api/v1/auth/invitations/lookup", params={"token": "ratelimittoken"}
                )
                for _ in range(31)
            ]
            assert responses[-1].status_code == 429, responses[-1].text
        finally:
            auth_router_module.limiter.enabled = original_enabled
            auth_router_module.limiter.reset()

    async def test_sabotage_skip_the_expiry_check_would_let_an_expired_token_through(
        self, async_client, test_db, monkeypatch
    ):
        """If lookup_user_invitation's clock were broken (reporting a time

        before the invitation's real expiry), an already-expired invitation
        would show a real email instead of 400 AUTH_INVITATION_EXPIRED — the
        test above (test_lookup_expired_invitation) is what would catch it.
        """
        import os
        import uuid
        from datetime import UTC, datetime, timedelta
        from hashlib import sha256

        from app.api.v1.auth import service as auth_service
        from app.models.user import User, UserInvitation

        user = User(
            id=uuid.uuid4(),
            name="Coach Sabotage",
            email=f"coach-sabotage-{uuid.uuid4().hex[:8]}@example.com",
            password_hash=None,
            status="pending",
            is_verified=False,
        )
        test_db.add(user)
        await test_db.flush()

        raw_token = os.urandom(32).hex()
        token_hash = sha256(raw_token.encode()).hexdigest()
        real_expiry = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)  # already expired
        invitation = UserInvitation(
            id=uuid.uuid4(), user_id=user.id, token_hash=token_hash, expires_at=real_expiry,
        )
        test_db.add(invitation)
        await test_db.commit()

        # Sabotage: the clock the expiry check reads from reports a time
        # before the invitation's real expiry — equivalent to the expiry
        # comparison being skipped/broken.
        monkeypatch.setattr(auth_service, "_now", lambda: real_expiry - timedelta(hours=1))

        resp = await async_client.get(
            "/api/v1/auth/invitations/lookup", params={"token": raw_token}
        )
        assert resp.status_code == 200, "sabotage should have let an expired token through"
