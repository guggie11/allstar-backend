"""Registering with Google (design v4 boards 08 and 09)."""
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import delete, select

from app.api.v1.auth import oauth
from app.core.config import settings
from app.core.security import hash_password
from app.core.seed import seed_roles
from app.models.audit import AuditLog
from app.models.rbac import Role, UserRole
from app.models.registration import RegistrantProfile
from app.models.token import LoginAttempt, RefreshToken
from app.models.user import User
from tests.test_oauth_google_login import _Google

CB = "/api/v1/auth/oauth/google/callback"
API = "/api/v1/registration"


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("gsign-%@example.com"))))]
    for model, col in ((RegistrantProfile, RegistrantProfile.user_id), (UserRole, UserRole.user_id),
                       (RefreshToken, RefreshToken.user_id), (AuditLog, AuditLog.user_id)):
        await test_db.execute(delete(model).where(col.in_(users)))
    await test_db.execute(delete(LoginAttempt).where(LoginAttempt.email.like("gsign-%@example.com")))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    await test_db.commit()


@pytest.fixture
def google(monkeypatch, fake_redis):
    monkeypatch.setattr(settings, "ALLOW_REGISTRATION", False)
    monkeypatch.setattr(settings, "REGISTRATION_OPEN", True)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://app.test")
    monkeypatch.setattr(settings, "OAUTH_ERROR_REDIRECT", "https://app.test/login")
    monkeypatch.setattr(settings, "OAUTH_SUCCESS_REDIRECT", "https://app.test/oauth/callback")
    monkeypatch.setattr(oauth, "redis_client", fake_redis)
    monkeypatch.setattr(oauth.httpx, "AsyncClient", _Google)
    monkeypatch.setattr(_Google, "token_status", 200)

    async def answer(email: str, intent: str = "login", sub: str | None = None, name: str = "Sari  Dari Google"):
        monkeypatch.setattr(_Google, "userinfo", {"sub": sub or f"g-{uuid.uuid4().hex[:8]}", "email": email,
                                                  "name": name, "email_verified": True})
        state = f"st-{uuid.uuid4().hex[:8]}"
        await fake_redis.set(f"oauth_state:{state}", f"google:{intent}")
        return state

    return answer


def _email():
    return f"gsign-{uuid.uuid4().hex[:8]}@example.com"


def _where(resp) -> tuple[str, dict]:
    loc = urlsplit(resp.headers["location"])
    return f"{loc.scheme}://{loc.netloc}{loc.path}", parse_qs(loc.query)


def _cookies(resp) -> dict[str, str]:
    """name -> raw Set-Cookie line."""
    out = {}
    for line in resp.headers.get_list("set-cookie"):
        out[line.split("=", 1)[0]] = line
    return out


def _value(line: str) -> str:
    return line.split("=", 1)[1].split(";", 1)[0]


async def _ticket(async_client, google, email, intent="login", **kw):
    resp = await async_client.get(f"{CB}?code=c&state={await google(email, intent, **kw)}")
    cookies = _cookies(resp)
    return resp, cookies


def _jar(cookies: dict) -> dict:
    return {"Cookie": "; ".join(f"{k}={_value(v)}" for k, v in cookies.items() if k in ("allstar_signup", "csrf_token")),
            "X-CSRF-Token": _value(cookies["csrf_token"])}


BODY = {"kind": "parent", "name": "Sari Wulandari", "phone": "0812 3456 7890", "relation": "Ibu"}


# ── The callback ────────────────────────────────────────────────────────────

async def test_a_new_address_from_the_login_page_gets_an_offer_not_an_account(async_client, test_db, google):
    email = _email()
    resp, cookies = await _ticket(async_client, google, email)
    assert _where(resp) == ("https://app.test/login", {"oauth_error": ["no_account"]})
    ticket = cookies["allstar_signup"]
    assert "HttpOnly" in ticket and "Path=/api/v1/registration" in ticket and "Max-Age=1800" in ticket
    assert "refresh_token" not in cookies
    assert (await test_db.execute(select(User).where(User.email == email))).first() is None

    seen = await async_client.get(f"{API}/google", headers=_jar(cookies))
    assert seen.status_code == 200
    assert seen.json()["data"] == {"email": email, "name": "Sari Dari Google"}


async def test_a_new_address_from_the_daftar_page_goes_back_there(async_client, google):
    resp, cookies = await _ticket(async_client, google, _email(), intent="register")
    assert _where(resp) == ("https://app.test/daftar", {"google": ["1"]})
    assert "allstar_signup" in cookies


async def test_closed_registration_makes_no_offer(async_client, google, monkeypatch):
    monkeypatch.setattr(settings, "REGISTRATION_OPEN", False)
    resp, cookies = await _ticket(async_client, google, _email(), intent="register")
    assert _where(resp) == ("https://app.test/daftar", {"oauth_error": ["not_registered"]})
    assert "allstar_signup" not in cookies


async def test_errors_go_back_to_the_page_the_sign_in_started_from(async_client, google, fake_redis):
    state = await google(_email(), "register")
    resp = await async_client.get(f"{CB}?error=access_denied&state={state}")
    assert _where(resp) == ("https://app.test/daftar", {"oauth_error": ["cancelled"]})
    # The state is used up: the same link again is "expired", on the login page.
    again = await async_client.get(f"{CB}?code=c&state={state}")
    assert _where(again) == ("https://app.test/login", {"oauth_error": ["expired"]})


async def test_the_register_intent_is_remembered_from_the_first_step(async_client, google, fake_redis):
    import json

    resp = await async_client.get("/api/v1/auth/oauth/google?intent=register")
    state = parse_qs(urlsplit(resp.headers["location"]).query)["state"][0]
    assert json.loads(await fake_redis.get(f"oauth_state:{state}")) == {"provider": "google", "intent": "register"}
    odd = await async_client.get("/api/v1/auth/oauth/google?intent=admin")
    state = parse_qs(urlsplit(odd.headers["location"]).query)["state"][0]
    assert json.loads(await fake_redis.get(f"oauth_state:{state}")) == {"provider": "google", "intent": "login"}


async def test_an_existing_account_from_the_daftar_page_is_signed_in_and_linked(async_client, test_db, google):
    email = _email()
    uid = uuid.uuid4()
    test_db.add(User(id=uid, name="Lama", email=email, status="active", is_verified=True,
                     password_hash=hash_password("Rahasia#2026")))
    await test_db.commit()
    resp, cookies = await _ticket(async_client, google, email, intent="register", sub="g-lama")
    assert _where(resp) == ("https://app.test/oauth/callback", {"next": ["/daftar"]})
    assert "refresh_token" in cookies and "allstar_signup" not in cookies
    test_db.expire_all()
    user = await test_db.get(User, uid)
    # Verified before: the owner's password stays, Google is added beside it.
    assert (user.oauth_id, user.password_hash is not None) == ("g-lama", True)


async def test_google_drops_a_password_set_on_an_unverified_registration(async_client, test_db, google):
    """Someone opened a registration with this address and a password of their own.
    The real owner signs in with Google: that password and its sessions stop working."""
    email = _email()
    uid = uuid.uuid4()
    test_db.add(User(id=uid, name="Penyerobot", email=email, status="active", is_verified=False,
                     password_hash=hash_password("Rahasia#2026")))
    test_db.add(RefreshToken(id=uuid.uuid4(), user_id=uid, token_hash=f"h-{uuid.uuid4().hex}",
                             expires_at=oauth._utcnow() + timedelta(days=7)))
    await test_db.commit()
    resp, _ = await _ticket(async_client, google, email)
    assert resp.headers["location"] == "https://app.test/oauth/callback"
    test_db.expire_all()
    user = await test_db.get(User, uid)
    assert (user.is_verified, user.password_hash) == (True, None)
    live = (await test_db.execute(
        select(RefreshToken).where(RefreshToken.user_id == uid, RefreshToken.revoked_at.is_(None))
    )).scalars().all()
    assert len(live) == 1  # only the session Google just opened
    login = await async_client.post("/api/v1/auth/login", json={"email": email, "password": "Rahasia#2026"})
    assert login.status_code == 401


# ── Finishing the registration ──────────────────────────────────────────────

async def test_finishing_creates_a_verified_password_less_account_linked_to_google(async_client, test_db, google):
    await seed_roles(test_db)
    email = _email()
    _, cookies = await _ticket(async_client, google, email, sub="g-baru")
    res = await async_client.post(f"{API}/google/account", headers=_jar(cookies), json=BODY)
    assert res.status_code == 201, res.text
    set_now = _cookies(res)
    assert "refresh_token" in set_now
    assert 'allstar_signup=""' in set_now["allstar_signup"] or "Max-Age=0" in set_now["allstar_signup"]

    test_db.expire_all()
    user = (await test_db.execute(select(User).where(User.email == email))).scalar_one()
    assert (user.status, user.is_verified, user.password_hash) == ("active", True, None)
    assert (user.oauth_provider, user.oauth_id, user.name) == ("google", "g-baru", "Sari Wulandari")
    profile = await test_db.get(RegistrantProfile, user.id)
    assert (profile.kind, profile.phone, profile.relation) == ("parent", "081234567890", "Ibu")
    slug = (await test_db.execute(
        select(Role.slug).join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == user.id)
    )).scalar_one()
    assert slug == "parent"
    audit = (await test_db.execute(
        select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.module == "registration")
    )).scalar_one()
    assert audit.new_value == {"kind": "parent", "method": "google"}

    me = await async_client.get(f"{API}/me", headers={"Authorization": f"Bearer {res.json()['data']['access_token']}"})
    assert me.json()["data"]["email_verified"] is True

    # One ticket, one account.
    again = await async_client.post(f"{API}/google/account", headers=_jar(cookies), json=BODY)
    assert again.status_code == 410
    assert (await async_client.get(f"{API}/google", headers=_jar(cookies))).status_code == 410


async def test_an_adult_finishes_without_a_relation(async_client, test_db, google):
    await seed_roles(test_db)
    email = _email()
    _, cookies = await _ticket(async_client, google, email)
    res = await async_client.post(f"{API}/google/account", headers=_jar(cookies),
                                  json={**BODY, "kind": "self", "relation": "Ayah"})
    assert res.status_code == 201, res.text
    test_db.expire_all()
    user = (await test_db.execute(select(User).where(User.email == email))).scalar_one()
    assert (await test_db.get(RegistrantProfile, user.id)).relation is None


async def test_a_bad_form_keeps_the_ticket(async_client, test_db, google):
    await seed_roles(test_db)
    _, cookies = await _ticket(async_client, google, _email())
    bad = await async_client.post(f"{API}/google/account", headers=_jar(cookies), json={**BODY, "relation": None})
    assert bad.status_code == 422
    assert (await async_client.post(f"{API}/google/account", headers=_jar(cookies), json=BODY)).status_code == 201


async def test_no_ticket_no_account(async_client, test_db, google):
    jar = {"Cookie": "allstar_signup=made-up; csrf_token=t", "X-CSRF-Token": "t"}
    assert (await async_client.get(f"{API}/google", headers=jar)).status_code == 410
    res = await async_client.post(f"{API}/google/account", headers=jar, json=BODY)
    assert res.status_code == 410
    assert res.json()["error"]["code"] == "REGISTRATION_GOOGLE_EXPIRED"


async def test_an_address_registered_in_the_meantime_is_not_taken_twice(async_client, test_db, google):
    await seed_roles(test_db)
    email = _email()
    _, cookies = await _ticket(async_client, google, email)
    test_db.add(User(id=uuid.uuid4(), name="Cepat", email=email.upper(), status="active", is_verified=False))
    await test_db.commit()
    res = await async_client.post(f"{API}/google/account", headers=_jar(cookies), json=BODY)
    assert res.status_code == 409


async def test_finishing_needs_the_csrf_header_and_an_open_registration(async_client, test_db, google, monkeypatch):
    await seed_roles(test_db)
    _, cookies = await _ticket(async_client, google, _email())
    jar = _jar(cookies)
    no_csrf = await async_client.post(f"{API}/google/account", headers={"Cookie": jar["Cookie"]}, json=BODY)
    assert no_csrf.json()["error"]["code"] == "CSRF_TOKEN_INVALID"
    monkeypatch.setattr(settings, "REGISTRATION_OPEN", False)
    closed = await async_client.post(f"{API}/google/account", headers=jar, json=BODY)
    assert closed.json()["error"]["code"] == "REGISTRATION_CLOSED"


async def test_a_state_only_works_for_its_own_provider_and_known_intents(async_client, google, fake_redis):
    await google(_email())  # sets the userinfo Google will give
    await fake_redis.set("oauth_state:ms", "microsoft:login")
    resp = await async_client.get(f"{CB}?code=c&state=ms")
    assert _where(resp) == ("https://app.test/login", {"oauth_error": ["expired"]})
    # An intent the server never writes is read as a plain login.
    await fake_redis.set("oauth_state:odd", "google:admin")
    resp = await async_client.get(f"{CB}?code=c&state=odd")
    assert _where(resp) == ("https://app.test/login", {"oauth_error": ["no_account"]})


async def test_the_google_details_are_not_shown_while_registration_is_closed(async_client, google, monkeypatch):
    _, cookies = await _ticket(async_client, google, _email())
    monkeypatch.setattr(settings, "REGISTRATION_OPEN", False)
    res = await async_client.get(f"{API}/google", headers=_jar(cookies))
    assert res.json()["error"]["code"] == "REGISTRATION_CLOSED"

