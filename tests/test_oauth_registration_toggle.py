"""Login SSO tidak boleh menjadi jalan pintas pendaftaran saat ALLOW_REGISTRATION mati."""
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select

from app.api.v1.auth import oauth
from app.api.v1.auth.oauth import get_or_create_oauth_user
from app.core.config import settings
from app.models.user import User


async def _count(db, email: str) -> int:
    return await db.scalar(select(func.count()).select_from(User).where(User.email == email))


async def test_unknown_email_rejected_when_registration_closed(test_db):
    email = "orang-asing@example.com"
    with pytest.raises(oauth.UnknownAccount) as exc:
        await get_or_create_oauth_user(
            test_db, email=email, name="Asing", provider="google", oauth_id="g-1", allow_create=False
        )
    # What Google said travels with it, for the registration offer.
    assert (exc.value.email, exc.value.oauth_id, exc.value.name) == (email, "g-1", "Asing")
    assert await _count(test_db, email) == 0


async def test_existing_member_can_still_sign_in_when_registration_closed(test_db):
    email = "anggota@example.com"
    test_db.add(User(id=uuid.uuid4(), name="Anggota", email=email, status="active", is_verified=True))
    await test_db.commit()

    user = await get_or_create_oauth_user(
        test_db, email=email, name="Anggota", provider="google", oauth_id="g-2", allow_create=False
    )
    assert user.email == email
    assert user.oauth_provider == "google"
    assert await _count(test_db, email) == 1


async def test_unknown_email_created_when_registration_open(test_db):
    email = "baru@example.com"
    user = await get_or_create_oauth_user(
        test_db, email=email, name="Baru", provider="google", oauth_id="g-3", allow_create=True
    )
    assert user.email == email
    assert await _count(test_db, email) == 1


class _Resp:
    def __init__(self, data: dict):
        self.status_code = 200
        self.text = ""
        self._data = data

    def json(self) -> dict:
        return self._data


class _FakeGoogle:
    """Stands in for httpx.AsyncClient: token exchange + userinfo for one email."""

    email = ""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, *args, **kwargs):
        return _Resp({"access_token": "provider-token"})

    async def get(self, *args, **kwargs):
        return _Resp({"sub": "g-http", "email": self.email, "name": "Asing", "email_verified": True})


async def test_callback_redirects_unknown_email_to_error_page(async_client, test_db, fake_redis, monkeypatch):
    email = "asing-http@example.com"
    monkeypatch.setattr(settings, "ALLOW_REGISTRATION", False)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(oauth, "redis_client", fake_redis)
    monkeypatch.setattr(_FakeGoogle, "email", email)
    monkeypatch.setattr(oauth.httpx, "AsyncClient", _FakeGoogle)
    await fake_redis.set("oauth_state:st-1", "google")

    resp = await async_client.get("/api/v1/auth/oauth/google/callback?code=c&state=st-1")

    assert resp.status_code in (302, 307)
    location = urlsplit(resp.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == settings.OAUTH_ERROR_REDIRECT
    assert parse_qs(location.query)["oauth_error"] == ["not_registered"]
    assert "refresh_token" not in resp.cookies
    assert await _count(test_db, email) == 0
