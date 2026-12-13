"""Cookie auth harus bertanda Secure bila COOKIE_SECURE aktif (situs HTTPS)."""
import pytest

from app.core.config import settings


def _set_cookies(resp) -> dict[str, str]:
    """Nama cookie -> header Set-Cookie lengkap."""
    return {h.split("=", 1)[0]: h for h in resp.headers.get_list("set-cookie")}


async def _login(async_client, create_test_user, email):
    user = await create_test_user(email=email, password="P@ssw0rd!123")
    resp = await async_client.post(
        "/api/v1/auth/login",
        json={"email": user.email, "password": "P@ssw0rd!123"},
    )
    assert resp.status_code == 200
    return user, resp


@pytest.mark.parametrize("secure", [True, False])
async def test_login_cookies_follow_setting(async_client, create_test_user, monkeypatch, secure):
    monkeypatch.setattr(settings, "COOKIE_SECURE", secure)
    _, resp = await _login(async_client, create_test_user, f"sc-login-{secure}@example.com")
    cookies = _set_cookies(resp)
    for name in ("refresh_token", "csrf_token"):
        assert name in cookies
        assert ("secure" in cookies[name].lower()) is secure, cookies[name]


@pytest.mark.parametrize("secure", [True, False])
async def test_refresh_cookie_follows_setting(async_client, create_test_user, monkeypatch, secure):
    monkeypatch.setattr(settings, "COOKIE_SECURE", secure)
    # Klien hanya mengirim balik cookie Secure lewat https, seperti browser.
    async_client.base_url = "https://test"
    await _login(async_client, create_test_user, f"sc-refresh-{secure}@example.com")
    resp = await async_client.post("/api/v1/auth/refresh")
    assert resp.status_code == 200
    cookie = _set_cookies(resp)["refresh_token"]
    assert ("secure" in cookie.lower()) is secure, cookie


async def test_logout_clears_secure_cookies(async_client, create_test_user, monkeypatch):
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    async_client.base_url = "https://test"
    _, login_r = await _login(async_client, create_test_user, "sc-logout@example.com")
    token = login_r.json()["data"]["access_token"]
    headers = {"Authorization": f"Bearer {token}", "X-CSRF-Token": login_r.cookies.get("csrf_token", "")}
    resp = await async_client.post("/api/v1/auth/logout", headers=headers)
    assert resp.status_code == 200
    cookies = _set_cookies(resp)
    for name in ("refresh_token", "csrf_token"):
        assert "max-age=0" in cookies[name].lower(), cookies[name]
        assert "secure" in cookies[name].lower(), cookies[name]


def test_cookie_secure_defaults_off():
    """Default mati supaya pengembangan lokal lewat http://localhost tetap bisa login."""
    from app.core.config import Settings
    assert Settings.model_fields["COOKIE_SECURE"].default is False
