"""Login with Google: who gets in, what they get, and that nothing leaks."""
import logging
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select

from app.api.v1.auth import oauth
from app.core.config import settings
from app.models.audit import AuditLog
from app.models.token import LoginAttempt, RefreshToken
from app.models.user import User


class _Resp:
    def __init__(self, data: dict, status: int = 200):
        self.status_code = status
        self.text = ""
        self._data = data

    def json(self) -> dict:
        return self._data


class _Google:
    """Stands in for httpx.AsyncClient; the test sets what Google answers."""

    userinfo: dict = {}
    token_status = 200

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, *args, **kwargs):
        return _Resp({"access_token": "provider-token"}, self.token_status)

    async def get(self, *args, **kwargs):
        return _Resp(self.userinfo)


@pytest.fixture
def google(monkeypatch, fake_redis):
    monkeypatch.setattr(settings, "ALLOW_REGISTRATION", False)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(oauth, "redis_client", fake_redis)
    monkeypatch.setattr(oauth.httpx, "AsyncClient", _Google)
    monkeypatch.setattr(_Google, "token_status", 200)

    async def answer(email: str, verified=True, sub="g-123"):
        info = {"sub": sub, "email": email, "name": "Dari Google"}
        if verified is not None:
            info["email_verified"] = verified
        monkeypatch.setattr(_Google, "userinfo", info)
        state = f"st-{uuid.uuid4().hex[:8]}"
        await fake_redis.set(f"oauth_state:{state}", "google")
        return state

    return answer


async def _member(test_db, email, **kw):
    user = User(id=uuid.uuid4(), name="Anggota", email=email, status=kw.pop("status", "active"),
                is_verified=kw.pop("is_verified", True), **kw)
    test_db.add(user)
    await test_db.commit()
    return user.id


def _error(resp) -> str | None:
    loc = urlsplit(resp.headers["location"])
    return (parse_qs(loc.query).get("oauth_error") or [None])[0]


async def test_a_member_signs_in_with_cookies_and_no_token_in_the_url(async_client, test_db, google):
    email = f"m-{uuid.uuid4().hex[:6]}@example.com"
    uid = await _member(test_db, email.replace("m-", "M-").replace("example", "Example"))  # typed by an admin
    state = await google(email)  # Google answers in lower case

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert resp.status_code in (302, 307)
    assert resp.headers["location"] == settings.OAUTH_SUCCESS_REDIRECT
    assert "token" not in resp.headers["location"]
    assert resp.cookies.get("refresh_token") and resp.cookies.get("csrf_token")

    # The login page then trades the cookie for an access token.
    res = await async_client.post("/api/v1/auth/refresh")
    assert res.status_code == 200 and res.json()["data"]["access_token"]

    test_db.expire_all()
    user = await test_db.get(User, uid)
    assert user.last_login_at is not None and user.oauth_provider == "google" and user.oauth_id == "g-123"
    assert await test_db.scalar(
        select(func.count()).select_from(LoginAttempt).where(func.lower(LoginAttempt.email) == email)
    ) == 1
    audit = (await test_db.execute(select(AuditLog).where(AuditLog.entity_id == str(uid)))).scalars().all()
    assert [(a.action, a.module) for a in audit] == [("login", "auth")]


@pytest.mark.parametrize("status", ["inactive", "suspended"])
async def test_a_switched_off_account_cannot_get_in_through_google(async_client, test_db, google, status):
    email = f"off-{uuid.uuid4().hex[:6]}@example.com"
    uid = await _member(test_db, email, status=status)
    state = await google(email)
    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "account_inactive"
    assert "refresh_token" not in resp.cookies
    assert await test_db.scalar(select(func.count()).select_from(RefreshToken).where(RefreshToken.user_id == uid)) == 0


@pytest.mark.parametrize("verified", [False, None])
async def test_an_address_google_has_not_verified_is_not_linked(async_client, test_db, google, verified):
    email = f"unv-{uuid.uuid4().hex[:6]}@example.com"
    uid = await _member(test_db, email)
    state = await google(email, verified=verified)
    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "email_unverified"
    test_db.expire_all()
    assert (await test_db.get(User, uid)).oauth_id is None


async def test_an_invited_coach_is_activated_by_signing_in_with_google(async_client, test_db, google):
    email = f"inv-{uuid.uuid4().hex[:6]}@example.com"
    uid = await _member(test_db, email, status="pending", is_verified=False)
    state = await google(email)
    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) is None and resp.cookies.get("refresh_token")
    test_db.expire_all()
    user = await test_db.get(User, uid)
    assert (user.status, user.is_verified) == ("active", True)


async def test_errors_reach_the_login_page_as_codes(async_client, google, fake_redis):
    # Cancelled at Google.
    resp = await async_client.get("/api/v1/auth/oauth/google/callback?error=access_denied")
    assert _error(resp) == "cancelled"
    # A state that expired or was never issued.
    resp = await async_client.get("/api/v1/auth/oauth/google/callback?code=c&state=nope")
    assert _error(resp) == "expired"
    assert urlsplit(resp.headers["location"]).path == urlsplit(settings.OAUTH_ERROR_REDIRECT).path


async def test_provider_trouble_is_logged_and_shown_as_failed(async_client, google, monkeypatch, caplog):
    state = await google("x@example.com")
    monkeypatch.setattr(_Google, "token_status", 500)
    with caplog.at_level(logging.WARNING, logger="app.api.v1.auth.router"):
        resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "failed"
    assert any("OAUTH_TOKEN_EXCHANGE_FAILED" in r.getMessage() for r in caplog.records)


async def test_a_crash_is_logged_with_its_trace(async_client, google, monkeypatch, caplog):
    state = await google("x@example.com")

    async def boom(*_a, **_k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(oauth, "get_or_create_oauth_user", boom)
    with caplog.at_level(logging.ERROR, logger="app.api.v1.auth.router"):
        resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "failed"
    assert any(r.exc_info for r in caplog.records)


async def test_the_start_asks_google_to_let_the_user_pick_an_account(async_client, google):
    resp = await async_client.get("/api/v1/auth/oauth/google")
    q = parse_qs(urlsplit(resp.headers["location"]).query)
    assert q["prompt"] == ["select_account"] and q["scope"] == ["openid email profile"]


async def test_not_configured_sends_the_browser_back_to_login(async_client, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "")
    resp = await async_client.get("/api/v1/auth/oauth/google")
    assert resp.status_code in (302, 307) and _error(resp) == "not_configured"


async def test_a_changed_google_account_moves_the_link_and_leaves_a_trace(async_client, test_db, google, caplog):
    email = f"chg-{uuid.uuid4().hex[:6]}@example.com"
    uid = await _member(test_db, email, oauth_provider="google", oauth_id="g-old")
    state = await google(email, sub="g-new")
    with caplog.at_level(logging.WARNING, logger="app.api.v1.auth.oauth"):
        resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) is None
    test_db.expire_all()
    assert (await test_db.get(User, uid)).oauth_id == "g-new"
    assert any("g-old" in r.getMessage() and "g-new" in r.getMessage() for r in caplog.records)

    # The same account again: no warning.
    caplog.clear()
    state = await google(email, sub="g-new")
    with caplog.at_level(logging.WARNING, logger="app.api.v1.auth.oauth"):
        await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert not [r for r in caplog.records if "link changed" in r.getMessage()]
