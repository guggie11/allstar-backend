"""/api/v1/registration — self-service sign-up for parents and adult athletes.

Everything here is about the caller's own registration: access is decided by
ownership (the account that created the athlete), not by permissions. The
club's side of the process (reviewing, trial session, accepting) comes later.
"""
import logging
import uuid

from fastapi import APIRouter, Cookie, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.api.v1.auth import email as email_service
from app.api.v1.auth.oauth import _issue_tokens
from app.api.v1.auth.router import limiter  # one limiter: tests switch it off in one place
from app.api.v1.registration import google as google_signup
from app.api.v1.registration import service
from app.core.audit import audit_after_commit
from app.core.config import settings
from app.core.exceptions import AppException
from app.models.user import User
from app.schemas.auth import TokenResponse, UserBriefResponse
from app.schemas.common import SuccessResponse
from app.schemas.registration import (
    AccountCreate,
    AccountUpdate,
    AthleteIn,
    AthleteOut,
    GoogleAccountCreate,
    GoogleSignupOut,
    LevelOut,
    ProgramOption,
    RegistrationOut,
    SubmitIn,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/registration", tags=["registration"])


def _require_open() -> None:
    if not settings.REGISTRATION_OPEN:
        raise AppException(
            "REGISTRATION_CLOSED",
            "Pendaftaran online belum dibuka. Hubungi pengurus klub.",
            403,
        )


async def _me(payload: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> User:
    try:
        user_id = uuid.UUID(payload["sub"])
    except (KeyError, ValueError):
        raise AppException("FORBIDDEN", "Akses ditolak", 403) from None
    user = await db.get(User, user_id)
    if user is None or user.deleted_at is not None:
        raise AppException("FORBIDDEN", "Akses ditolak", 403)
    return user


def _set_session(response: Response, raw_refresh: str) -> None:
    """Same cookies as a password login (auth/router.py)."""
    common = {"samesite": "lax", "secure": settings.COOKIE_SECURE, "max_age": 7 * 24 * 3600}
    response.set_cookie("refresh_token", raw_refresh, httponly=True, **common)
    response.set_cookie("csrf_token", str(uuid.uuid4()), httponly=False, **common)


async def _summary(db: AsyncSession, user: User) -> RegistrationOut:
    profile = await service.get_profile(db, user.id)
    root = await service.family_root_id(db, user.id)
    athletes = await service.list_athletes(db, root)
    today = service.club_today()
    venues = await service.venues_map(db)
    return RegistrationOut(
        kind=profile.kind, name=user.name, email=user.email, phone=profile.phone, relation=profile.relation,
        email_verified=user.is_verified, athletes=[service.athlete_out(a, today, venues) for a in athletes],
    )


@router.get("/programs", response_model=SuccessResponse[list[ProgramOption]])
async def programs(db: AsyncSession = Depends(get_db)):
    """Programs to pick from, with their weekly times. Public: shown before an account exists."""
    _require_open()
    return SuccessResponse(data=[ProgramOption(**p) for p in await service.list_programs(db)], message="OK")


@router.get("/levels", response_model=SuccessResponse[list[LevelOut]])
async def levels(db: AsyncSession = Depends(get_db)):
    """Active class levels, for Daftar's 'Level terakhir' select (Tahap B §Owner decision 3)."""
    _require_open()
    return SuccessResponse(data=await service.list_levels(db), message="OK")


@router.post("/account", response_model=SuccessResponse[TokenResponse], status_code=201)
@limiter.limit("5/hour")
async def create_account(
    request: Request,
    response: Response,
    body: AccountCreate,
    db: AsyncSession = Depends(get_db),
):
    """Step 1: the account. Signs the new account in straight away, so the form
    can carry on while the verification email is on its way."""
    _require_open()
    user, raw_token = await service.create_account(db, body)
    try:
        await email_service.send_verification_email(user.email, raw_token)
    except Exception:  # noqa: BLE001
        logger.warning("verification email for new registrant %s not sent", user.id, exc_info=True)
    access_token, raw_refresh = await _issue_tokens(db, user)
    await audit_after_commit(
        db, action="create", module="registration", user_id=user.id, entity_id=str(user.id),
        new_value={"kind": body.kind}, request=request, refresh=(user,),
    )
    _set_session(response, raw_refresh)
    return SuccessResponse(
        data=TokenResponse(access_token=access_token, user=UserBriefResponse.model_validate(user)),
        message="Akun dibuat. Cek email untuk verifikasi.",
    )


@router.get("/google", response_model=SuccessResponse[GoogleSignupOut])
async def google_details(allstar_signup: str | None = Cookie(default=None)):
    """The name and email Google gave, to show on the Daftar page."""
    _require_open()
    g = await google_signup.peek(allstar_signup)
    return SuccessResponse(data=GoogleSignupOut(email=g["email"], name=g["name"]), message="OK")


@router.post("/google/account", response_model=SuccessResponse[TokenResponse], status_code=201)
@limiter.limit("5/hour")
async def create_google_account(
    request: Request,
    response: Response,
    body: GoogleAccountCreate,
    allstar_signup: str | None = Cookie(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Step 1 with Google: the account is verified and linked to Google, no password."""
    _require_open()
    google = await google_signup.take(allstar_signup)
    user = await google_signup.create_account(db, google, body.kind, body.name, body.phone, body.relation)
    access_token, raw_refresh = await _issue_tokens(db, user)
    await audit_after_commit(
        db, action="create", module="registration", user_id=user.id, entity_id=str(user.id),
        new_value={"kind": body.kind, "method": google["provider"]}, request=request, refresh=(user,),
    )
    _set_session(response, raw_refresh)
    google_signup.clear_ticket_cookie(response)
    return SuccessResponse(
        data=TokenResponse(access_token=access_token, user=UserBriefResponse.model_validate(user)),
        message="Akun dibuat dengan Google",
    )


@router.get("/me", response_model=SuccessResponse[RegistrationOut])
async def me(user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await _summary(db, user), message="OK")


@router.patch("/me", response_model=SuccessResponse[RegistrationOut])
async def update_me(body: AccountUpdate, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    await service.update_account(db, user.id, body)
    await db.refresh(user)
    return SuccessResponse(data=await _summary(db, user), message="Data akun disimpan")


@router.post("/resend-verification", response_model=SuccessResponse[None])
@limiter.limit("3/hour")
async def resend_verification(request: Request, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    """Send the verification link again to the signed-in account's own address."""
    from app.api.v1.auth import service as auth_service

    await service.get_profile(db, user.id)
    raw_token = await auth_service.resend_verification(db, user.email)
    if raw_token:
        try:
            await email_service.send_verification_email(user.email, raw_token)
        except Exception:  # noqa: BLE001
            logger.warning("verification email for registrant %s not sent", user.id, exc_info=True)
            raise AppException("EMAIL_NOT_SENT", "Email gagal dikirim. Coba lagi beberapa menit lagi.", 503) from None
    return SuccessResponse(data=None, message="Tautan verifikasi dikirim ulang")


@router.post("/athletes", response_model=SuccessResponse[AthleteOut], status_code=201)
async def add_athlete(body: AthleteIn, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    _require_open()
    athlete = await service.add_athlete(db, user.id, body)
    return SuccessResponse(data=service.athlete_out(athlete), message="Data disimpan")


# Changing or removing a draft stays possible while registration is closed:
# a parent can still tidy up what they began. Nothing new gets in, nothing is sent.
@router.put("/athletes/{athlete_id}", response_model=SuccessResponse[AthleteOut])
async def update_athlete(
    athlete_id: uuid.UUID, body: AthleteIn, user: User = Depends(_me), db: AsyncSession = Depends(get_db)
):
    athlete = await service.update_athlete(db, user.id, athlete_id, body)
    return SuccessResponse(data=service.athlete_out(athlete), message="Data disimpan")


@router.delete("/athletes/{athlete_id}", response_model=SuccessResponse[None])
async def delete_athlete(athlete_id: uuid.UUID, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    await service.delete_athlete(db, user.id, athlete_id)
    return SuccessResponse(data=None, message="Data dihapus")


@router.post("/submit", response_model=SuccessResponse[RegistrationOut])
async def submit(
    request: Request, body: SubmitIn, user: User = Depends(_me), db: AsyncSession = Depends(get_db)
):
    """Steps 3–4: consents once for everyone, then every draft is sent."""
    _require_open()
    sent = await service.submit(db, user, body)
    pairs = [(a.name, a.reg_no) for a in sent]
    await audit_after_commit(
        db, action="submit", module="registration", user_id=user.id, entity_id=str(user.id),
        new_value={"reg_no": [n for _, n in pairs], "media": body.media}, request=request, refresh=(user,),
    )
    try:
        await email_service.send_registration_received_email(user.email, pairs)
    except Exception:  # noqa: BLE001
        # The registration is in; the status page shows it even without the mail.
        logger.warning("registration confirmation for %s not sent", [n for _, n in pairs], exc_info=True)
    await db.refresh(user)
    return SuccessResponse(data=await _summary(db, user), message="Pendaftaran terkirim")
