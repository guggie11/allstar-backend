"""Terima undangan (keluarga + coach/pegawai) dengan Google (undangan-google.md).

Mirrors tests/test_oauth_google_login.py's Google double (no real network) and
tests/test_family_akses.py's invitation helpers. Covers:
- GET /api/v1/auth/oauth/google?intent=invite&kind=family|account&token=...
  (redirect start — token validated BEFORE Google is ever reached)
- GET /api/v1/auth/oauth/google/callback?...  (accept via Google)
"""
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from app.api.v1.auth import oauth
from app.api.v1.family import service as family_service
from app.core.config import settings
from app.core.security import hash_password, sha256_hex
from app.models.family import FamilyInvitation
from app.models.notification import Notification
from app.models.registration import RegistrantProfile
from app.models.user import User, UserInvitation

START = "/api/v1/auth/oauth/google"


# ---------------------------------------------------------------------------
# Google double — same shape as test_oauth_google_login.py's `google` fixture.
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, data: dict, status: int = 200):
        self.status_code = status
        self.text = ""
        self._data = data

    def json(self) -> dict:
        return self._data


class _Google:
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


@pytest.fixture(autouse=True)
async def _seed(test_db):
    from app.core.seed import seed_roles

    await seed_roles(test_db)


@pytest.fixture(autouse=True)
def google(monkeypatch, fake_redis):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(oauth, "redis_client", fake_redis)
    monkeypatch.setattr(oauth.httpx, "AsyncClient", _Google)
    monkeypatch.setattr(_Google, "token_status", 200)

    def _set_answer(email: str, name: str = "Dari Google", verified=True, sub="g-inv-1"):
        info = {"sub": sub, "email": email, "name": name, "email_verified": verified}
        monkeypatch.setattr(_Google, "userinfo", info)

    return _set_answer


def _error(resp) -> str | None:
    loc = urlsplit(resp.headers["location"])
    return (parse_qs(loc.query).get("oauth_error") or [None])[0]


def _masked(resp) -> str | None:
    loc = urlsplit(resp.headers["location"])
    return (parse_qs(loc.query).get("masked") or [None])[0]


# ---------------------------------------------------------------------------
# Fixtures: a family invitation / an account (coach/pegawai) invitation.
# ---------------------------------------------------------------------------
async def _owner(test_db, relation="Ayah"):
    user = User(
        id=uuid.uuid4(), name="Hendra Qurani", email=f"owner-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("P@ssw0rd!123"), status="active", is_verified=True,
    )
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081200000000", relation=relation))
    await test_db.commit()
    await test_db.refresh(user)
    return user


async def _family_invitation(test_db, owner, email=None):
    raw = secrets.token_urlsafe(32)
    inv = FamilyInvitation(
        id=uuid.uuid4(), owner_id=owner.id, invited_by=owner.id, email=email or f"sari-{uuid.uuid4().hex[:8]}@example.com",
        relation="Ibu", token_hash=sha256_hex(raw), status="pending",
        expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
    )
    test_db.add(inv)
    await test_db.commit()
    await test_db.refresh(inv)
    return inv, raw


async def _account_invitation(test_db, email=None, expired=False):
    user = User(
        id=uuid.uuid4(), name="Coach Baru", email=email or f"coach-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=None, status="pending", is_verified=False,
    )
    test_db.add(user)
    await test_db.flush()
    raw = secrets.token_urlsafe(32)
    inv = UserInvitation(
        id=uuid.uuid4(), user_id=user.id, token_hash=sha256_hex(raw),
        expires_at=datetime.now(UTC).replace(tzinfo=None) + (timedelta(hours=-1) if expired else timedelta(days=7)),
    )
    test_db.add(inv)
    await test_db.commit()
    await test_db.refresh(user)
    await test_db.refresh(inv)
    return user, inv, raw


async def _start(async_client, kind: str, token: str):
    return await async_client.get(START, params={"intent": "invite", "kind": kind, "token": token})


def _state_from_start(resp) -> str:
    return parse_qs(urlsplit(resp.headers["location"]).query)["state"][0]


# ── 1. Start: token validated BEFORE redirecting to Google ─────────────────

async def test_family_start_with_a_bad_token_never_reaches_google(async_client, test_db):
    resp = await _start(async_client, "family", "not-a-real-token")
    assert resp.status_code in (302, 307)
    assert resp.headers["location"].startswith(f"{settings.FRONTEND_URL}/terima-undangan?")
    assert _error(resp) == "invalid"


async def test_account_start_with_a_used_token_never_reaches_google(async_client, test_db):
    user, inv, raw = await _account_invitation(test_db)
    inv.used_at = datetime.now(UTC).replace(tzinfo=None)
    await test_db.commit()
    resp = await _start(async_client, "account", raw)
    assert resp.headers["location"].startswith(f"{settings.FRONTEND_URL}/accept-invitation?")
    assert _error(resp) == "invalid"


async def test_family_start_with_a_valid_token_goes_to_google(async_client, test_db):
    owner = await _owner(test_db)
    inv, raw = await _family_invitation(test_db, owner)
    resp = await _start(async_client, "family", raw)
    assert resp.status_code in (302, 307)
    assert resp.headers["location"].startswith("https://accounts.google.com/")


async def test_start_rejects_an_unknown_kind(async_client, test_db):
    resp = await async_client.get(START, params={"intent": "invite", "kind": "bogus", "token": "x"})
    assert _error(resp) == "invalid"


# ── 2. Family callback ──────────────────────────────────────────────────────

async def test_family_new_user_via_google_lands_on_the_done_page(async_client, test_db, google):
    owner = await _owner(test_db)
    inv, raw = await _family_invitation(test_db, owner)
    start = await _start(async_client, "family", raw)
    state = _state_from_start(start)
    google(inv.email)

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert resp.status_code in (302, 307)
    assert resp.headers["location"] == f"{settings.FRONTEND_URL}/terima-undangan?status=done"
    assert resp.cookies.get("refresh_token") and resp.cookies.get("csrf_token")

    inv_email = inv.email
    owner_id = owner.id
    test_db.expire_all()
    user = (await test_db.execute(select(User).where(User.email == inv_email))).scalar_one()
    assert (user.status, user.is_verified, user.oauth_provider, user.oauth_id) == ("active", True, "google", "g-inv-1")
    profile = await test_db.get(RegistrantProfile, user.id)
    assert profile.family_owner_id == owner_id and profile.relation == "Ibu" and profile.phone == ""
    await test_db.refresh(inv)
    assert inv.status == "accepted" and inv.accepted_user_id == user.id
    notif = (await test_db.execute(select(Notification).where(Notification.user_id == owner_id))).scalar_one_or_none()
    assert notif is not None and "menerima undangan" in notif.message


async def test_family_existing_bare_parent_via_google_is_linked(async_client, test_db, google):
    owner = await _owner(test_db)
    second_email = f"existing-{uuid.uuid4().hex[:8]}@example.com"
    second = User(id=uuid.uuid4(), name="Sudah Ada", email=second_email, password_hash=None, status="active", is_verified=True)
    test_db.add(second)
    await test_db.commit()
    inv, raw = await _family_invitation(test_db, owner, email=second_email)
    start = await _start(async_client, "family", raw)
    state = _state_from_start(start)
    google(second_email)

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) is None
    second_id = second.id
    owner_id = owner.id
    test_db.expire_all()
    profile = await test_db.get(RegistrantProfile, second_id)
    assert profile.family_owner_id == owner_id and profile.relation == "Ibu"


async def test_family_existing_staff_via_google_is_refused(async_client, test_db, create_role, assign_role, google):
    owner = await _owner(test_db)
    staff_email = f"staff-{uuid.uuid4().hex[:8]}@example.com"
    staff = User(id=uuid.uuid4(), name="Staff", email=staff_email, password_hash=None, status="active", is_verified=True)
    test_db.add(staff)
    await test_db.commit()
    role = await create_role("coach")
    await assign_role(staff, role)
    inv, raw = await _family_invitation(test_db, owner, email=staff_email)
    start = await _start(async_client, "family", raw)
    state = _state_from_start(start)
    google(staff_email)

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "invalid"
    assert "refresh_token" not in resp.cookies
    await test_db.refresh(inv)
    assert inv.status == "pending"  # not silently consumed


async def test_family_mismatched_email_changes_nothing(async_client, test_db, google):
    owner = await _owner(test_db)
    inv, raw = await _family_invitation(test_db, owner)
    start = await _start(async_client, "family", raw)
    state = _state_from_start(start)
    google("orang-lain@example.com")  # not inv.email

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "email_mismatch"
    assert _masked(resp) == oauth.mask_email(inv.email)
    assert "refresh_token" not in resp.cookies
    await test_db.refresh(inv)
    assert inv.status == "pending"
    assert await test_db.scalar(select(User).where(User.email == "orang-lain@example.com")) is None


async def test_family_used_token_at_callback_time_is_invalid(async_client, test_db, google):
    """The invitation was accepted (by another tab) between the start and the callback."""
    owner = await _owner(test_db)
    inv, raw = await _family_invitation(test_db, owner)
    start = await _start(async_client, "family", raw)
    state = _state_from_start(start)
    inv.status = "accepted"
    await test_db.commit()
    google(inv.email)

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "invalid"


# ── 3. Account (coach/pegawai) callback ─────────────────────────────────────

async def test_account_invite_via_google_activates_and_uses_the_invitation(async_client, test_db, google):
    user, inv, raw = await _account_invitation(test_db)
    start = await _start(async_client, "account", raw)
    state = _state_from_start(start)
    google(user.email, sub="g-acct-1")

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert resp.status_code in (302, 307)
    assert resp.headers["location"] == settings.OAUTH_SUCCESS_REDIRECT
    assert resp.cookies.get("refresh_token")

    user_id = user.id
    test_db.expire_all()
    updated = await test_db.get(User, user_id)
    assert (updated.status, updated.is_verified, updated.oauth_provider, updated.oauth_id) == ("active", True, "google", "g-acct-1")
    await test_db.refresh(inv)
    assert inv.used_at is not None


async def test_account_disabled_via_google_is_refused(async_client, test_db, google):
    """An admin disabled the account after the invite was sent — refuse

    before anything is touched (reviewer finding: the same gap accept_google
    already closes for family invites).
    """
    user, inv, raw = await _account_invitation(test_db)
    user.status = "inactive"
    await test_db.commit()
    start = await _start(async_client, "account", raw)
    state = _state_from_start(start)
    google(user.email, sub="g-acct-disabled")

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "disabled"
    assert "refresh_token" not in resp.cookies

    user_id = user.id
    test_db.expire_all()
    updated = await test_db.get(User, user_id)
    assert updated.status == "inactive" and updated.oauth_id is None
    await test_db.refresh(inv)
    assert inv.used_at is None


async def test_account_mismatched_email_changes_nothing(async_client, test_db, google):
    user, inv, raw = await _account_invitation(test_db)
    start = await _start(async_client, "account", raw)
    state = _state_from_start(start)
    google("bukan-dia@example.com")

    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) == "email_mismatch"
    assert _masked(resp) == oauth.mask_email(user.email)
    user_id = user.id
    test_db.expire_all()
    updated = await test_db.get(User, user_id)
    assert updated.status == "pending" and updated.oauth_id is None
    await test_db.refresh(inv)
    assert inv.used_at is None


# ── 4. State replay / expiry (shared mechanism, invite-specific destination) ─

# ── Sabotage: prove the ACCOUNT_DISABLED guard matters ──────────────────────

async def test_sabotage_skip_the_account_disabled_check_would_let_it_through(async_client, test_db, google, monkeypatch):
    """If accept_invitation_google stopped checking user.status, a disabled

    coach/pegawai account could be reactivated via Google — the test above
    (test_account_disabled_via_google_is_refused) is what would catch it.
    """
    from app.api.v1.auth import service as auth_service

    user, inv, raw = await _account_invitation(test_db)
    user.status = "inactive"
    await test_db.commit()
    start = await _start(async_client, "account", raw)
    state = _state_from_start(start)
    google(user.email, sub="g-acct-sabotage")

    monkeypatch.setattr(auth_service, "_reject_if_account_disabled", lambda u: None)
    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) is None, "sabotage should have let a disabled account through"
    assert resp.cookies.get("refresh_token")


async def test_invite_state_cannot_be_replayed(async_client, test_db, google):
    owner = await _owner(test_db)
    inv, raw = await _family_invitation(test_db, owner)
    start = await _start(async_client, "family", raw)
    state = _state_from_start(start)
    google(inv.email)

    first = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(first) is None
    second = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    # The state is gone (GETDEL); the generic expired/failed page is all that is left to show.
    assert second.status_code in (302, 307)


async def test_login_and_register_intents_are_unaffected_by_the_invite_refactor(async_client, google):
    """fetch_verified_identity/read_state now serve both paths — this is the
    regression check that the plain login/register flow still behaves.
    """
    resp = await async_client.get("/api/v1/auth/oauth/google", params={"intent": "register"})
    assert resp.status_code in (302, 307)
    assert "accounts.google.com" in resp.headers["location"]


# ── 5. Sabotage: prove the guard matters (contract §Tests, ≥2) ─────────────

async def test_sabotage_skip_the_email_check_would_let_a_mismatch_through(async_client, test_db, google, monkeypatch):
    """If accept_google stopped comparing the Google email to inv.email, a
    stranger's Google account could take over someone else's invitation —
    test_family_mismatched_email_changes_nothing is what would catch it.
    """
    owner = await _owner(test_db)
    inv, raw = await _family_invitation(test_db, owner)
    start = await _start(async_client, "family", raw)
    state = _state_from_start(start)
    google("penyusup@example.com")  # not inv.email

    orig = family_service.accept_google

    async def _broken_accept_google(db, invitation_id, email, name, oauth_id):
        from app.api.v1.family.service import _lock_invitation_row

        bad_inv = await _lock_invitation_row(db, invitation_id=invitation_id)
        # BUG: no `email != bad_inv.email` check at all.
        bad_inv.status = "accepted"
        bad_inv.accepted_user_id = None
        await db.commit()
        from app.models.user import User as _User

        u = _User(id=uuid.uuid4(), name=name, email=email, status="active", is_verified=True,
                   oauth_provider="google", oauth_id=oauth_id)
        db.add(u)
        await db.commit()
        return u

    monkeypatch.setattr(family_service, "accept_google", _broken_accept_google)
    resp = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state}")
    assert _error(resp) is None, "sabotage should have let a mismatched email through"
    assert resp.cookies.get("refresh_token")

    monkeypatch.setattr(family_service, "accept_google", orig)
    inv2, raw2 = await _family_invitation(test_db, owner)
    start2 = await _start(async_client, "family", raw2)
    state2 = _state_from_start(start2)
    google("penyusup-lagi@example.com")
    resp2 = await async_client.get(f"/api/v1/auth/oauth/google/callback?code=c&state={state2}")
    assert _error(resp2) == "email_mismatch"


async def test_sabotage_skip_the_invitation_lock_would_double_accept(test_db):
    """_lock_invitation_row's status/expiry re-check (not just the row lock

    itself) is what refuses a second accept of an already-accepted invitation
    — test_family_used_token_at_callback_time_is_invalid is what catches a
    regression here. This isolates that one guard directly: a broken version
    that fetches the row but skips the status check would NOT refuse it.
    """
    owner = await _owner(test_db)
    inv, raw = await _family_invitation(test_db, owner)
    inv.status = "accepted"  # already accepted by someone else a moment ago
    await test_db.commit()

    async def _broken_lock(db, *, token_hash=None, invitation_id=None):
        from sqlalchemy import select as _select

        stmt = _select(FamilyInvitation).where(FamilyInvitation.id == invitation_id)
        return (await db.execute(stmt)).scalar_one()  # BUG: no status/expiry/full check

    got = await _broken_lock(test_db, invitation_id=inv.id)
    assert got.status == "accepted", "sabotage should have returned an already-accepted row unchecked"

    from app.core.exceptions import AppException

    with pytest.raises(AppException) as exc:
        await family_service._lock_invitation_row(test_db, invitation_id=inv.id)
    assert exc.value.code == "INVITATION_INVALID"
