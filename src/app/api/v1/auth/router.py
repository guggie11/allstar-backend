"""Auth API router — all /api/v1/auth/* endpoints."""
import contextlib
import logging
import uuid

from fastapi import APIRouter, Cookie, Depends, Request, Response
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.api.v1.auth import email as email_service
from app.api.v1.auth import oauth as oauth_service
from app.api.v1.auth import service
from app.core.audit import log_action
from app.core.config import settings
from app.core.exceptions import AppException
from app.core.redis import redis_client
from app.models.token import RefreshToken
from app.schemas.auth import (
    AcceptInvitationRequest,
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    RoleBrief,
    TokenResponse,
    UserBriefResponse,
    UserResponse,
)
from app.schemas.common import SuccessResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])
limiter = Limiter(key_func=get_remote_address)


@router.post("/register", response_model=SuccessResponse[dict])
@limiter.limit("5/hour")
async def register(
    request: Request,
    body: RegisterRequest,
    db: AsyncSession = Depends(get_db),
):
    if not settings.ALLOW_REGISTRATION:
        raise AppException(
            code="REGISTRATION_DISABLED",
            message="Pendaftaran mandiri ditutup. Hubungi pengurus klub untuk dibuatkan akun.",
            status_code=403,
        )
    user, raw_token = await service.register_user(db, body.name, body.email, body.password)
    # The account exists either way; a mail failure is logged, the user can
    # ask for the link again.
    try:
        await email_service.send_verification_email(user.email, raw_token)
    except Exception:  # noqa: BLE001
        logger.warning("verification email to %s not sent", user.email, exc_info=True)
    return SuccessResponse(
        data={"id": str(user.id), "email": user.email, "name": user.name, "status": user.status},
        message="Registrasi berhasil, cek email untuk verifikasi",
    )


@router.post("/login", response_model=SuccessResponse[TokenResponse])
@limiter.limit("10/minute")
async def login(
    request: Request,
    body: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    ip = request.client.host if request.client else None
    ua = request.headers.get("User-Agent")
    access_token, _jti, raw_refresh, user = await service.login_user(
        db, body.email, body.password, ip_address=ip, user_agent=ua
    )

    # Audit: login success
    with contextlib.suppress(Exception):
        await log_action(db, user_id=user.id, action="login", module="auth", entity_id=str(user.id), request=request)
        await db.commit()

    # Set cookies
    csrf_token = str(uuid.uuid4())
    response.set_cookie(
        "refresh_token",
        raw_refresh,
        httponly=True,
        samesite="lax",
        secure=settings.COOKIE_SECURE,
        max_age=7 * 24 * 3600,
    )
    response.set_cookie(
        "csrf_token",
        csrf_token,
        httponly=False,
        samesite="lax",
        secure=settings.COOKIE_SECURE,
        max_age=7 * 24 * 3600,
    )

    return SuccessResponse(
        data=TokenResponse(
            access_token=access_token,
            token_type="bearer",
            user=UserBriefResponse.model_validate(user),
        ),
        message="Login berhasil",
    )


@router.post("/logout", response_model=SuccessResponse[None])
async def logout(
    request: Request,
    response: Response,
    payload: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    jti = payload.get("jti")
    token_exp = payload.get("exp", 0)
    raw_refresh = request.cookies.get("refresh_token")

    if jti:
        await service.logout_user(db, jti, token_exp, raw_refresh)

    response.delete_cookie("refresh_token", secure=settings.COOKIE_SECURE, samesite="lax")
    response.delete_cookie("csrf_token", secure=settings.COOKIE_SECURE, samesite="lax")
    return SuccessResponse(data=None, message="Logout berhasil")


@router.post("/logout-all", response_model=SuccessResponse[dict])
async def logout_all(
    request: Request,
    response: Response,
    payload: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Revoke all active sessions for the current user."""
    user_id = uuid.UUID(payload["sub"])
    jti = payload.get("jti")
    token_exp = payload.get("exp", 0)

    # Blacklist current access token
    if jti:
        now_ts = int(service._now().timestamp())
        ttl = max(token_exp - now_ts, 1)
        await redis_client.setex(f"blacklist:{jti}", ttl, "1")

    # Count active refresh tokens before revoking
    count_result = await db.execute(
        select(RefreshToken).where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
    )
    sessions_revoked = len(count_result.scalars().all())

    # Bulk-revoke all active refresh tokens
    if sessions_revoked > 0:
        now = service._now()
        await db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        await db.commit()

    response.delete_cookie("refresh_token", secure=settings.COOKIE_SECURE, samesite="lax")
    response.delete_cookie("csrf_token", secure=settings.COOKIE_SECURE, samesite="lax")
    return SuccessResponse(
        data={"sessions_revoked": sessions_revoked},
        message="Semua sesi berhasil diakhiri",
    )


@router.post("/refresh", response_model=SuccessResponse[dict])
async def refresh(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    refresh_token: str | None = Cookie(default=None),
):
    from app.core.exceptions import AppException

    if not refresh_token:
        raise AppException("AUTH_TOKEN_INVALID", "Refresh token tidak ditemukan", 401)

    ip = request.client.host if request.client else None
    ua = request.headers.get("User-Agent")
    new_access, _new_jti, new_raw = await service.refresh_tokens(
        db, refresh_token, ip_address=ip, user_agent=ua
    )

    response.set_cookie(
        "refresh_token",
        new_raw,
        httponly=True,
        samesite="lax",
        secure=settings.COOKIE_SECURE,
        max_age=7 * 24 * 3600,
    )

    return SuccessResponse(data={"access_token": new_access}, message="Token diperbarui")


@router.post("/forgot-password", response_model=SuccessResponse[None])
@limiter.limit("5/hour")
async def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    raw_token = await service.forgot_password(db, body.email)
    if raw_token:
        # Same answer either way (no account probing); the failure is logged.
        try:
            await email_service.send_reset_email(body.email, raw_token)
        except Exception:  # noqa: BLE001
            logger.warning("password reset email to %s not sent", body.email, exc_info=True)
    return SuccessResponse(data=None, message="Jika email terdaftar, link reset akan dikirim")


@router.post("/reset-password", response_model=SuccessResponse[None])
async def reset_password(
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    await service.reset_password(db, body.token, body.password)
    return SuccessResponse(data=None, message="Password berhasil diubah")


@router.get("/verify-email", response_model=SuccessResponse[None])
async def verify_email(
    token: str,
    db: AsyncSession = Depends(get_db),
):
    await service.verify_email(db, token)
    return SuccessResponse(data=None, message="Email berhasil diverifikasi")


@router.post("/resend-verification", response_model=SuccessResponse[None])
async def resend_verification(
    body: ResendVerificationRequest,
    db: AsyncSession = Depends(get_db),
):
    raw_token = await service.resend_verification(db, body.email)
    if raw_token:
        try:
            await email_service.send_verification_email(body.email, raw_token)
        except Exception:  # noqa: BLE001
            logger.warning("verification email to %s not sent", body.email, exc_info=True)
    return SuccessResponse(
        data=None,
        message="Jika email terdaftar dan belum diverifikasi, email akan dikirim",
    )


@router.post("/accept-invitation", response_model=SuccessResponse[None])
async def accept_invitation(
    body: AcceptInvitationRequest,
    db: AsyncSession = Depends(get_db),
):
    await service.accept_invitation(db, body.token, body.password)
    return SuccessResponse(data=None, message="Password berhasil dibuat, silakan login")


@router.get("/me", response_model=SuccessResponse[UserResponse])
async def get_me(
    payload: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = uuid.UUID(payload["sub"])
    user = await service.get_user_by_id(db, user_id)

    data = UserResponse.model_validate(user)
    # Relations are eager-loaded by get_user_by_id, so this touches no DB.
    data.roles = [
        RoleBrief(id=ur.role.id, name=ur.role.name, slug=ur.role.slug)
        for ur in (user.user_roles or [])
        if ur.role is not None
    ]
    data.permissions = service.collect_permissions(user)
    return SuccessResponse(data=data, message="OK")


# ---------------------------------------------------------------------------
# OAuth / SSO endpoints (C2)
# ---------------------------------------------------------------------------

_SUPPORTED_PROVIDERS = {"google", "microsoft", "tgsso"}


#: What the login page is told when SSO fails: a fixed code, never free text
#: (the page shows its own wording; a message in the URL could be forged).
_OAUTH_ERROR_CODES = {
    "OAUTH_INVALID_STATE": "expired",
    "OAUTH_ACCOUNT_INACTIVE": "account_inactive",
    "OAUTH_EMAIL_UNVERIFIED": "email_unverified",
    "OAUTH_MISSING_EMAIL": "email_unverified",
}


def _page(intent: str) -> str:
    """The page a sign-in started from: the login page or the Daftar page."""
    if intent == "register":
        return f"{settings.FRONTEND_URL}/daftar"
    return settings.OAUTH_ERROR_REDIRECT


def _oauth_error(code: str, intent: str = "login"):
    from urllib.parse import urlencode

    from fastapi.responses import RedirectResponse

    return RedirectResponse(url=f"{_page(intent)}?{urlencode({'oauth_error': code})}")


def _set_session_cookies(response, raw_refresh: str) -> None:
    common = {"samesite": "lax", "secure": settings.COOKIE_SECURE, "max_age": 7 * 24 * 3600}
    response.set_cookie("refresh_token", raw_refresh, httponly=True, **common)
    response.set_cookie("csrf_token", str(uuid.uuid4()), httponly=False, **common)


@router.get("/oauth/{provider}")
async def oauth_redirect(provider: str, intent: str = "login"):
    """Redirect browser to the OAuth provider's authorization page.

    ``intent=register`` comes from the Daftar page: the browser is sent back
    there, with the Google details ready when the address is new.
    """
    from fastapi.responses import RedirectResponse

    intent = intent if intent in oauth_service.INTENTS else "login"
    # The browser navigates here: answer with a page, not JSON.
    if provider not in _SUPPORTED_PROVIDERS or not oauth_service.is_provider_configured(provider, settings):
        return _oauth_error("not_configured", intent)
    auth_url = await oauth_service.get_oauth_redirect_url(provider, settings, intent)
    return RedirectResponse(url=auth_url)


@router.get("/oauth/{provider}/callback")
async def oauth_callback(
    provider: str,
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Handle the callback from an OAuth provider.

    On success only cookies travel back: the refresh token (httpOnly) and the
    CSRF token. The login page then asks /auth/refresh for an access token, so
    no token ever sits in a URL (browser history, proxy logs).

    A new address, while self-registration is open, gets a short-lived
    sign-up ticket instead (httpOnly cookie for /api/v1/registration only) and
    is sent to the Daftar page, which offers to finish the registration.
    """
    from fastapi.responses import RedirectResponse

    from app.api.v1.registration import google as google_signup
    from app.core.exceptions import AppException

    if provider not in _SUPPORTED_PROVIDERS:
        return _oauth_error("failed")

    intent = "login"
    if state:
        try:
            intent = await oauth_service.read_state(provider, state)
        except AppException:
            return _oauth_error("expired")
    if error:
        # access_denied = the user pressed Cancel at the provider.
        return _oauth_error("cancelled" if error == "access_denied" else "failed", intent)
    if not code or not state:
        return _oauth_error("failed", intent)

    try:
        _access, raw_refresh, user = await oauth_service.handle_oauth_callback(provider, code, db, settings)
    except oauth_service.UnknownAccount as unknown:
        if not (settings.REGISTRATION_OPEN and provider == "google"):
            return _oauth_error("not_registered", intent)
        ticket = await google_signup.create_ticket(unknown)
        target = f"{settings.FRONTEND_URL}/daftar?google=1" if intent == "register" else None
        response = RedirectResponse(url=target) if target else _oauth_error("no_account", intent)
        google_signup.set_ticket_cookie(response, ticket)
        return response
    except AppException as exc:
        known = _OAUTH_ERROR_CODES.get(exc.code)
        if known is None:  # provider trouble (token exchange, userinfo): worth a look
            logger.warning("oauth %s callback failed: %s %s", provider, exc.code, exc.message)
        return _oauth_error(known or "failed", intent)
    except Exception:  # noqa: BLE001 - the browser gets a page, the log gets the trace
        logger.exception("oauth %s callback crashed", provider)
        return _oauth_error("failed", intent)

    try:
        await log_action(
            db, user_id=user.id, action="login", module="auth", entity_id=str(user.id),
            new_value={"method": provider}, request=request,
        )
        await db.commit()
    except Exception:  # noqa: BLE001 - an audit hiccup must not undo a good login
        logger.warning("audit of %s login for user %s not saved", provider, user.id, exc_info=True)

    # From the Daftar page with an address that already has an account: the
    # account is now linked to Google; the app carries on with registration.
    url = settings.OAUTH_SUCCESS_REDIRECT + ("?next=/daftar" if intent == "register" else "")
    response = RedirectResponse(url=url)
    _set_session_cookies(response, raw_refresh)
    return response
