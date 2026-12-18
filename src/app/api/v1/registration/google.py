"""Registering with Google (design v4 boards 08 and 09).

When Google vouches for an address that has no account and self-registration
is open, the callback does not create anything. It stores what Google said
under a random ticket (Redis, 30 minutes) and gives the browser that ticket
as an httpOnly cookie scoped to /api/v1/registration. The Daftar page then
shows the name and email from Google and asks for what Google does not know:
the kind of registration, a phone number, and the relation to the child.
Only then is the account created, already verified and linked to Google,
without a password.
"""
import json
import secrets
import uuid

from fastapi import Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.redis as redis_module
from app.core import exceptions as exc
from app.core.config import settings
from app.core.exceptions import AppException
from app.models.rbac import UserRole
from app.models.registration import RegistrantProfile
from app.models.user import User

COOKIE = "allstar_signup"
COOKIE_PATH = "/api/v1/registration"
TTL = 30 * 60


def _key(ticket: str) -> str:
    return f"google_signup:{ticket}"


async def create_ticket(unknown) -> str:
    """Remember what the provider said about a new address; return the ticket."""
    ticket = secrets.token_urlsafe(32)
    payload = {
        "provider": unknown.provider,
        "oauth_id": unknown.oauth_id,
        "email": unknown.email.strip().lower(),
        "name": " ".join((unknown.name or "").split())[:100],
    }
    await redis_module.redis_client.setex(_key(ticket), TTL, json.dumps(payload))
    return ticket


def set_ticket_cookie(response: Response, ticket: str) -> None:
    common = {"samesite": "lax", "secure": settings.COOKIE_SECURE, "max_age": TTL}
    response.set_cookie(COOKIE, ticket, httponly=True, path=COOKIE_PATH, **common)
    # The Daftar page sends this back as X-CSRF-Token with its POST: there
    # is no session yet to have given it one.
    response.set_cookie("csrf_token", str(uuid.uuid4()), httponly=False, **{**common, "max_age": 7 * 24 * 3600})


def clear_ticket_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE, path=COOKIE_PATH, secure=settings.COOKIE_SECURE, samesite="lax")


def _expired() -> AppException:
    return AppException(
        "REGISTRATION_GOOGLE_EXPIRED",
        "Waktu pendaftaran dengan Google habis. Klik Lanjut dengan Google sekali lagi.",
        410,
    )


async def peek(ticket: str | None) -> dict:
    """What Google said, without using the ticket up."""
    raw = await redis_module.redis_client.get(_key(ticket)) if ticket else None
    if not raw:
        raise _expired()
    return json.loads(raw)


async def take(ticket: str | None) -> dict:
    """Use the ticket up: a second request with it finds nothing."""
    raw = await redis_module.redis_client.getdel(_key(ticket)) if ticket else None
    if not raw:
        raise _expired()
    return json.loads(raw)


async def create_account(db: AsyncSession, google: dict, kind: str, name: str, phone: str, relation: str | None) -> User:
    """A verified, password-less account linked to the Google identity."""
    from app.api.v1.registration.service import registrant_role

    email = google["email"]
    if (await db.execute(select(User.id).where(func.lower(User.email) == email))).first() is not None:
        # Someone registered this address in the meantime.
        raise exc.auth_email_already_exists()
    role = await registrant_role(db, kind)
    user = User(
        id=uuid.uuid4(), name=name, email=email, password_hash=None, status="active", is_verified=True,
        oauth_provider=google["provider"], oauth_id=google["oauth_id"],
    )
    db.add(user)
    await db.flush()
    db.add(RegistrantProfile(user_id=user.id, kind=kind, phone=phone, relation=relation))
    db.add(UserRole(user_id=user.id, role_id=role.id))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise exc.auth_email_already_exists() from None
    await db.refresh(user)
    return user
