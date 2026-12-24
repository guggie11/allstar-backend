"""Provider-agnostic OAuth/SSO helper (Google, Microsoft, TGSSO via OIDC)."""
import json
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import redis_client

logger = logging.getLogger(__name__)


def _utcnow():
    from datetime import UTC, datetime

    return datetime.now(UTC).replace(tzinfo=None)

if TYPE_CHECKING:
    from app.models.user import User

# ---------------------------------------------------------------------------
# Provider registry
# ---------------------------------------------------------------------------

PROVIDERS: dict[str, dict] = {
    "google": {
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "userinfo_url": "https://www.googleapis.com/oauth2/v3/userinfo",
        "scope": "openid email profile",
    },
    "microsoft": {
        "auth_url": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        "userinfo_url": "https://graph.microsoft.com/v1.0/me",
        "scope": "openid email profile",
    },
    "tgsso": {
        # All endpoints come from env vars (custom OIDC)
        "scope": "openid email profile",
    },
}

_STATE_TTL = 300  # 5 minutes

#: Where the sign-in started. "register" = the Daftar page (design board 09).
#: "invite" = accepting a family or coach/pegawai invitation with Google
#: (undangan-google.md): the state then also carries which kind and which
#: invitation row (see OAuthState below).
INTENTS = ("login", "register", "invite")

#: kind values accepted alongside intent=invite.
INVITE_KINDS = ("family", "account")


@dataclass(frozen=True)
class OAuthState:
    """What a consumed oauth_state row told us (read_state)."""

    intent: str
    invite_kind: str | None = None
    invite_id: str | None = None


class UnknownAccount(Exception):
    """The provider vouched for an address that has no account here.

    Carries what the provider said, so the caller can offer registration.
    """

    def __init__(self, provider: str, oauth_id: str, email: str, name: str):
        super().__init__(email)
        self.provider = provider
        self.oauth_id = oauth_id
        self.email = email
        self.name = name


def mask_email(email: str) -> str:
    """'sari@contoh.id' -> 's***@contoh.id' (contract: never show the full invited address back)."""
    local, _, domain = (email or "").partition("@")
    if not local:
        return email or ""
    return f"{local[0]}***@{domain}" if domain else f"{local[0]}***"


class InviteEmailMismatch(Exception):
    """The Google account's verified email does not match the invitation's email.

    Carries the invitation's (masked) address so the callback can tell the
    FE which address the invitation was for, without echoing it in full.
    """

    def __init__(self, invited_email: str):
        self.masked_email = mask_email(invited_email)
        super().__init__(self.masked_email)


def _get_provider_config(provider: str, settings) -> dict:
    """Return merged provider config with values from settings."""
    cfg = dict(PROVIDERS[provider])

    if provider == "google":
        cfg["client_id"] = settings.GOOGLE_CLIENT_ID
        cfg["client_secret"] = settings.GOOGLE_CLIENT_SECRET
        cfg["redirect_uri"] = settings.GOOGLE_REDIRECT_URI

    elif provider == "microsoft":
        tenant = settings.MICROSOFT_TENANT_ID or "common"
        cfg["auth_url"] = cfg["auth_url"].replace("{tenant}", tenant)
        cfg["token_url"] = cfg["token_url"].replace("{tenant}", tenant)
        cfg["client_id"] = settings.MICROSOFT_CLIENT_ID
        cfg["client_secret"] = settings.MICROSOFT_CLIENT_SECRET
        cfg["redirect_uri"] = settings.MICROSOFT_REDIRECT_URI

    elif provider == "tgsso":
        cfg["auth_url"] = settings.TGSSO_AUTH_URL
        cfg["token_url"] = settings.TGSSO_TOKEN_URL
        cfg["userinfo_url"] = settings.TGSSO_USERINFO_URL
        cfg["client_id"] = settings.TGSSO_CLIENT_ID
        cfg["client_secret"] = settings.TGSSO_CLIENT_SECRET
        cfg["redirect_uri"] = settings.TGSSO_REDIRECT_URI

    return cfg


def is_provider_configured(provider: str, settings) -> bool:
    """Return True if the provider has a non-empty client_id."""
    cfg = _get_provider_config(provider, settings)
    return bool(cfg.get("client_id"))


async def get_oauth_redirect_url(
    provider: str,
    settings,
    intent: str = "login",
    invite_kind: str | None = None,
    invite_id: str | None = None,
) -> str:
    """Generate the authorization URL and persist state in Redis (5 min TTL).

    The state remembers where the sign-in started, so the callback can send
    the browser back to the same page. For intent=invite it also remembers
    which invitation (by id, never the raw token — see undangan-google.md
    §Backend point 1) so the callback can re-validate and act on it.
    """
    cfg = _get_provider_config(provider, settings)
    state = str(uuid.uuid4())
    payload: dict = {"provider": provider, "intent": intent}
    if invite_kind is not None:
        payload["kind"] = invite_kind
        payload["id"] = str(invite_id)
    await redis_client.setex(f"oauth_state:{state}", _STATE_TTL, json.dumps(payload))

    import urllib.parse

    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "scope": cfg["scope"],
        "state": state,
    }
    if provider == "google":
        params["access_type"] = "online"
        # Families share devices: let the user pick which Google account.
        params["prompt"] = "select_account"

    return cfg["auth_url"] + "?" + urllib.parse.urlencode(params)


async def read_state(provider: str, state: str) -> OAuthState:
    """Consume the state; return what it was created with.

    Raises OAUTH_INVALID_STATE when it is unknown, expired, used, or belongs
    to another provider.
    """
    from app.core.exceptions import AppException

    # GETDEL: a state works once, even when two callbacks race.
    stored = await redis_client.getdel(f"oauth_state:{state}")
    if not stored:
        raise AppException("OAUTH_INVALID_STATE", "Invalid or expired OAuth state", 400)
    stored = stored if isinstance(stored, str) else stored.decode()
    try:
        payload = json.loads(stored)
    except ValueError:
        # States written before intents were JSON-encoded hold "provider:intent".
        stored_provider, _, intent = stored.partition(":")
        payload = {"provider": stored_provider, "intent": intent}
    if payload.get("provider") != provider:
        raise AppException("OAUTH_INVALID_STATE", "State mismatch", 400)
    intent = payload.get("intent")
    intent = intent if intent in INTENTS else "login"
    return OAuthState(intent=intent, invite_kind=payload.get("kind"), invite_id=payload.get("id"))


async def fetch_verified_identity(provider: str, code: str, settings) -> tuple[str, str, str]:
    """Exchange the code for the provider's verified identity.

    Returns (email, name, oauth_id) once Google (or another provider) has
    vouched for the email. Raises the same AppExceptions as before
    (OAUTH_TOKEN_EXCHANGE_FAILED, OAUTH_USERINFO_FAILED, OAUTH_MISSING_EMAIL,
    OAUTH_EMAIL_UNVERIFIED) — callers that don't go through the generic
    get-or-create path (e.g. accepting an invitation) still get the same
    verification rules.
    """
    from app.core.exceptions import AppException

    cfg = _get_provider_config(provider, settings)

    # 2. Exchange code → access token
    async with httpx.AsyncClient(timeout=15) as client:
        token_resp = await client.post(
            cfg["token_url"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": cfg["redirect_uri"],
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
            },
            headers={"Accept": "application/json"},
        )
        if token_resp.status_code != 200:
            raise AppException(
                "OAUTH_TOKEN_EXCHANGE_FAILED",
                f"Token exchange failed: {token_resp.text[:200]}",
                400,
            )
        token_data = token_resp.json()
        provider_access_token = token_data.get("access_token")
        if not provider_access_token:
            raise AppException("OAUTH_TOKEN_EXCHANGE_FAILED", "No access_token in response", 400)

        # 3. Get user info
        userinfo_resp = await client.get(
            cfg["userinfo_url"],
            headers={"Authorization": f"Bearer {provider_access_token}"},
        )
        if userinfo_resp.status_code != 200:
            raise AppException(
                "OAUTH_USERINFO_FAILED",
                f"Userinfo request failed: {userinfo_resp.text[:200]}",
                400,
            )
        userinfo = userinfo_resp.json()

    # Normalize userinfo fields across providers
    email = (
        userinfo.get("email")
        or userinfo.get("mail")
        or userinfo.get("userPrincipalName", "")
    )
    name = (
        userinfo.get("name")
        or userinfo.get("displayName")
        or userinfo.get("givenName", "")
        or email.split("@")[0]
    )
    oauth_id = str(
        userinfo.get("sub")
        or userinfo.get("id")
        or userinfo.get("oid")
        or email
    )

    if not email:
        raise AppException("OAUTH_MISSING_EMAIL", "Provider did not return an email address", 400)
    # Linking by email is only safe when the provider vouches for it: Google
    # says so in email_verified. Anyone else who says False is refused too.
    verified = userinfo.get("email_verified")
    if verified is False or (provider == "google" and verified is not True):
        raise AppException("OAUTH_EMAIL_UNVERIFIED", "The provider has not verified this email address", 400)
    return email.strip().lower(), name, oauth_id


async def handle_oauth_callback(
    provider: str,
    code: str,
    db: AsyncSession,
    settings,
) -> tuple[str, str, "User"]:
    """
    Exchange the code, fetch the user's details, sign them in.
    The caller has already consumed the state (read_state).
    Returns (jwt_access_token, raw_refresh_token, user).
    Raises UnknownAccount when the address has no account and sign-up is closed.
    """
    email, name, oauth_id = await fetch_verified_identity(provider, code, settings)

    # 4. Get or create user
    user = await get_or_create_oauth_user(
        db,
        email=email,
        name=name,
        provider=provider,
        oauth_id=oauth_id,
        allow_create=settings.ALLOW_REGISTRATION,
    )

    # 5. Issue JWT + refresh token
    access_token, raw_refresh = await _issue_tokens(db, user)
    return access_token, raw_refresh, user


async def _issue_tokens(db: AsyncSession, user) -> tuple[str, str]:
    """Create and persist a JWT access token + refresh token for an OAuth user."""
    import uuid as _uuid
    from datetime import UTC, datetime, timedelta

    from app.core.security import create_access_token, create_raw_refresh_token
    from app.models.token import LoginAttempt, RefreshToken

    def _now() -> datetime:
        return datetime.now(UTC).replace(tzinfo=None)

    access_token, _jti = create_access_token(str(user.id))
    raw_refresh, refresh_hash = create_raw_refresh_token()

    refresh_token = RefreshToken(
        id=_uuid.uuid4(),
        user_id=user.id,
        token_hash=refresh_hash,
        expires_at=_now() + timedelta(days=7),
        ip_address=None,
        user_agent=None,
    )
    db.add(refresh_token)
    # Same bookkeeping as a password login.
    user.last_login_at = _now()
    user.failed_login_count = 0
    db.add(LoginAttempt(id=_uuid.uuid4(), email=user.email, ip_address=None, success=True))
    await db.commit()
    return access_token, raw_refresh


async def get_or_create_oauth_user(
    db: AsyncSession,
    email: str,
    name: str,
    provider: str,
    oauth_id: str,
    allow_create: bool,
):
    """Find user by email and update OAuth fields.

    An unknown email gets a new active user only when ``allow_create`` is set
    (ALLOW_REGISTRATION); otherwise SSO would bypass closed self sign-up.
    """
    from sqlalchemy import func

    from app.core.exceptions import AppException
    from app.models.user import User

    result = await db.execute(
        select(User).where(func.lower(User.email) == email.lower(), User.deleted_at.is_(None))
    )
    user = result.scalar_one_or_none()

    if user:
        if user.status not in ("active", "pending"):
            # Switched off by the club (inactive, suspended): Google is no way round it.
            raise AppException(
                "OAUTH_ACCOUNT_INACTIVE", "Akun Anda nonaktif. Hubungi pengurus klub.", 403
            )
        if user.status == "pending" or not user.is_verified:
            # Invited or unverified: signing in with the provider proves the
            # address, just as the invitation or verification link would.
            if not user.is_verified and user.password_hash:
                # Anyone can open a self-registration with someone else's
                # address and a password of their choosing. Once the real owner
                # proves the address, that password must not open the account:
                # drop it and every session it started. The owner can set a new
                # one through "Lupa kata sandi".
                from sqlalchemy import update

                from app.models.token import RefreshToken

                user.password_hash = None
                await db.execute(
                    update(RefreshToken)
                    .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
                    .values(revoked_at=_utcnow())
                )
                logger.warning("user %s: unverified password dropped on %s sign-in", user.id, provider)
            user.status = "active"
            user.is_verified = True
        if user.oauth_id and (user.oauth_provider, user.oauth_id) != (provider, oauth_id):
            # Same address, different provider account (e.g. the Google account
            # was recreated). Still the verified owner of the address, so the
            # link moves, but leave a trace.
            logger.warning(
                "user %s: %s sign-in link changed from %s:%s to %s:%s",
                user.id, email, user.oauth_provider, user.oauth_id, provider, oauth_id,
            )
        user.oauth_provider = provider
        user.oauth_id = oauth_id
        await db.commit()
        await db.refresh(user)
        return user

    if not allow_create:
        # The router turns this into "no account": an offer to register when
        # self-registration is open, a polite refusal when it is not.
        raise UnknownAccount(provider, oauth_id, email, name)

    # Create new user
    import uuid as _uuid

    new_user = User(
        id=_uuid.uuid4(),
        name=name,
        email=email,
        password_hash=None,
        status="active",
        is_verified=True,
        oauth_provider=provider,
        oauth_id=oauth_id,
    )
    db.add(new_user)
    await db.flush()

    # Assign default 'user' role
    from sqlalchemy import select as _select

    from app.models.rbac import Role, UserRole

    role_result = await db.execute(_select(Role).where(Role.slug == "user"))
    role = role_result.scalar_one_or_none()
    if role:
        db.add(UserRole(user_id=new_user.id, role_id=role.id))

    await db.commit()
    await db.refresh(new_user)
    return new_user
