"""Shared helper: a brand-new account created so someone can be invited in.

Coach & pegawai both use the same shape when the email given has no
account yet: a pending, unverified account with no password, plus a
fresh invitation token, added to the session in the same transaction as
the profile. Extracted here so the two pages do not copy-paste it.
"""
import os
import uuid
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User, UserInvitation

INVITE_DAYS = 7


def now_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def create_pending_account(db: AsyncSession, name: str, email: str) -> tuple[User, str]:
    """Add a pending ``User`` + ``UserInvitation`` to the session and flush.

    Does not commit. The caller owns the transaction boundary and must
    catch a ``users.email`` unique violation itself if two requests can
    race on the same new email (see staff.py's ``_link_account``).

    Returns the new user and the raw (unhashed) invitation token — the
    token is only ever shown once, here or as the mail-failure fallback
    link.
    """
    user = User(
        id=uuid.uuid4(), name=name, email=email, status="pending",
        is_verified=False, password_hash=None,
    )
    db.add(user)
    await db.flush()
    token = os.urandom(32).hex()
    db.add(UserInvitation(
        id=uuid.uuid4(), user_id=user.id,
        token_hash=sha256(token.encode()).hexdigest(),
        expires_at=now_utc() + timedelta(days=INVITE_DAYS),
    ))
    return user, token
