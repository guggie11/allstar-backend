"""Auth business logic service."""
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import exceptions as exc
from app.core.exceptions import AppException
from app.core.security import (
    create_access_token,
    create_raw_refresh_token,
    hash_password,
    sha256_hex,
    verify_password,
)
from app.models.rbac import Role, RolePermission, UserRole
from app.models.token import LoginAttempt, RefreshToken
from app.models.user import EmailVerification, PasswordHistory, PasswordReset, User


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _reject_if_account_disabled(user: User) -> None:
    """Shared guard for both coach/pegawai invite-accept paths (password and

    Google): an admin may have disabled the account between the invite being
    sent and it being accepted — refuse before anything is touched, same
    ACCOUNT_DISABLED code/status family/service.py's accept_google already
    uses for family invites.
    """
    if user.status in ("inactive", "suspended"):
        raise AppException("ACCOUNT_DISABLED", "Akun ini sedang dinonaktifkan. Hubungi pengurus klub.", 403)


async def register_user(db: AsyncSession, name: str, email: str, password: str) -> tuple[User, str]:
    # Check if email exists
    result = await db.execute(select(User).where(User.email == email))
    existing = result.scalar_one_or_none()
    if existing:
        raise exc.auth_email_already_exists()

    pw_hash = hash_password(password)
    user = User(
        id=uuid.uuid4(),
        name=name,
        email=email,
        password_hash=pw_hash,
        status="pending",
        is_verified=False,
    )
    db.add(user)
    await db.flush()  # get id

    # Create email verification token
    raw_token, token_hash = _generate_token_pair()
    verification = EmailVerification(
        id=uuid.uuid4(),
        user_id=user.id,
        token_hash=token_hash,
        expires_at=_now() + timedelta(hours=24),
    )
    db.add(verification)
    await db.commit()
    await db.refresh(user)
    return user, raw_token


def _generate_token_pair() -> tuple[str, str]:
    """Returns (raw_hex_token, sha256_hash)."""
    import os
    raw = os.urandom(32).hex()
    return raw, sha256_hex(raw)


async def login_user(
    db: AsyncSession,
    email: str,
    password: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[str, str, str, User]:
    """Returns (access_token, jti, raw_refresh_token, user)."""
    result = await db.execute(select(User).where(User.email == email, User.deleted_at.is_(None)))
    user = result.scalar_one_or_none()

    # Check account locked
    if user and user.locked_until and user.locked_until > _now():
        raise exc.auth_account_locked()

    # Verify password
    if not user or not user.password_hash or not verify_password(password, user.password_hash):
        if user:
            user.failed_login_count = (user.failed_login_count or 0) + 1
            if user.failed_login_count >= 5:
                user.locked_until = _now() + timedelta(minutes=15)
            db.add(LoginAttempt(
                id=uuid.uuid4(), email=email, ip_address=ip_address, success=False
            ))
            await db.commit()
            # Auto-create lockout notification
            if user.failed_login_count >= 5:
                import contextlib
                with contextlib.suppress(Exception):
                    from app.core.notifications import create_notification
                    await create_notification(
                        db,
                        user_id=user.id,
                        title="Akun terkunci",
                        message="Akun Anda terkunci selama 15 menit karena terlalu banyak percobaan login gagal",
                        type="warning",
                    )
        raise exc.auth_invalid_credentials()

    # Check account disabled (inactive/suspended) — only after the password has
    # been verified, so a wrong-password guess learns nothing about the
    # account's status; pending accounts are gated by is_verified below, not here.
    if user.status in ("inactive", "suspended"):
        db.add(LoginAttempt(id=uuid.uuid4(), email=email, ip_address=ip_address, success=True))
        await db.commit()
        raise exc.auth_account_disabled()

    # Check email verified
    if not user.is_verified:
        db.add(LoginAttempt(id=uuid.uuid4(), email=email, ip_address=ip_address, success=True))
        await db.commit()
        raise exc.auth_email_not_verified()

    # Success
    user.failed_login_count = 0
    user.last_login_at = _now()
    db.add(LoginAttempt(id=uuid.uuid4(), email=email, ip_address=ip_address, success=True))

    access_token, jti = create_access_token(str(user.id))
    raw_refresh, refresh_hash = create_raw_refresh_token()

    refresh_token = RefreshToken(
        id=uuid.uuid4(),
        user_id=user.id,
        token_hash=refresh_hash,
        expires_at=_now() + timedelta(days=7),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    db.add(refresh_token)
    await db.commit()
    await db.refresh(user)
    return access_token, jti, raw_refresh, user


async def logout_user(
    db: AsyncSession,
    jti: str,
    token_exp: int,
    raw_refresh_token: str | None,
) -> None:
    from app.core.redis import redis_client

    now_ts = int(_now().timestamp())
    ttl = max(token_exp - now_ts, 1)
    await redis_client.setex(f"blacklist:{jti}", ttl, "1")

    if raw_refresh_token:
        token_hash = sha256_hex(raw_refresh_token)
        result = await db.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
        rt = result.scalar_one_or_none()
        if rt and rt.revoked_at is None:
            rt.revoked_at = _now()
            await db.commit()


async def refresh_tokens(
    db: AsyncSession,
    raw_refresh_token: str,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[str, str, str]:
    """Returns (new_access_token, new_jti, new_raw_refresh_token)."""
    token_hash = sha256_hex(raw_refresh_token)
    result = await db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == token_hash)
    )
    rt = result.scalar_one_or_none()

    if not rt:
        raise exc.auth_token_invalid()

    # The account may have been switched off after this token was issued:
    # reject it and take the whole family down with it, same as a reuse.
    user_result = await db.execute(select(User).where(User.id == rt.user_id))
    owner = user_result.scalar_one_or_none()
    if owner is None or owner.deleted_at is not None or owner.status in ("inactive", "suspended"):
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == rt.user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=_now())
        )
        await db.commit()
        raise exc.auth_account_disabled()

    if rt.revoked_at is not None:
        # Token reuse detected — revoke all refresh tokens for this user
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == rt.user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=_now())
        )
        await db.commit()
        raise exc.auth_token_revoked()

    if rt.expires_at < _now():
        raise exc.auth_token_expired()

    # Rotate token
    rt.revoked_at = _now()
    new_access_token, new_jti = create_access_token(str(rt.user_id))
    new_raw, new_hash = create_raw_refresh_token()
    new_rt = RefreshToken(
        id=uuid.uuid4(),
        user_id=rt.user_id,
        token_hash=new_hash,
        expires_at=_now() + timedelta(days=7),
        ip_address=ip_address,
        user_agent=user_agent,
    )
    db.add(new_rt)
    await db.commit()
    return new_access_token, new_jti, new_raw


async def forgot_password(db: AsyncSession, email: str) -> str | None:
    """Returns raw_token if user exists (for email sending), else None."""
    result = await db.execute(
        select(User).where(User.email == email, User.deleted_at.is_(None))
    )
    user = result.scalar_one_or_none()
    if not user:
        return None

    raw_token, token_hash = _generate_token_pair()
    reset = PasswordReset(
        id=uuid.uuid4(),
        user_id=user.id,
        token_hash=token_hash,
        expires_at=_now() + timedelta(hours=1),
    )
    db.add(reset)
    await db.commit()
    return raw_token


async def reset_password(db: AsyncSession, token: str, new_password: str) -> None:
    token_hash = sha256_hex(token)
    result = await db.execute(
        select(PasswordReset).where(
            PasswordReset.token_hash == token_hash,
            PasswordReset.used_at.is_(None),
            PasswordReset.expires_at > _now(),
        )
    )
    pr = result.scalar_one_or_none()
    if not pr:
        raise exc.auth_invalid_reset_token()

    # Get user
    user_result = await db.execute(select(User).where(User.id == pr.user_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise exc.auth_user_not_found()

    # Check last 5 password histories
    history_result = await db.execute(
        select(PasswordHistory)
        .where(PasswordHistory.user_id == user.id)
        .order_by(PasswordHistory.created_at.desc())
        .limit(5)
    )
    histories = history_result.scalars().all()
    for hist in histories:
        if verify_password(new_password, hist.password_hash):
            raise exc.auth_same_password()

    # Also check current password
    if user.password_hash and verify_password(new_password, user.password_hash):
        raise exc.auth_same_password()

    # Save old hash to history
    if user.password_hash:
        db.add(PasswordHistory(id=uuid.uuid4(), user_id=user.id, password_hash=user.password_hash))

    # Update password
    user.password_hash = hash_password(new_password)
    pr.used_at = _now()

    # Revoke all refresh tokens
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=_now())
    )

    # Trim password history to 5
    all_history_result = await db.execute(
        select(PasswordHistory)
        .where(PasswordHistory.user_id == user.id)
        .order_by(PasswordHistory.created_at.desc())
    )
    all_hist = all_history_result.scalars().all()
    if len(all_hist) > 5:
        for old in all_hist[5:]:
            await db.delete(old)

    await db.commit()


async def verify_email(db: AsyncSession, token: str) -> None:
    token_hash = sha256_hex(token)
    result = await db.execute(
        select(EmailVerification).where(
            EmailVerification.token_hash == token_hash,
            EmailVerification.used_at.is_(None),
            EmailVerification.expires_at > _now(),
        )
    )
    ev = result.scalar_one_or_none()
    if not ev:
        raise exc.auth_invalid_verify_token()

    user_result = await db.execute(select(User).where(User.id == ev.user_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise exc.auth_user_not_found()

    user.is_verified = True
    user.status = "active"
    ev.used_at = _now()
    await db.commit()


async def resend_verification(db: AsyncSession, email: str) -> str | None:
    """Returns raw_token if user found and unverified, else None."""
    result = await db.execute(
        select(User).where(User.email == email, User.deleted_at.is_(None))
    )
    user = result.scalar_one_or_none()
    if not user or user.is_verified:
        return None

    # Invalidate old tokens
    await db.execute(
        update(EmailVerification)
        .where(EmailVerification.user_id == user.id, EmailVerification.used_at.is_(None))
        .values(used_at=_now())
    )

    raw_token, token_hash = _generate_token_pair()
    db.add(EmailVerification(
        id=uuid.uuid4(),
        user_id=user.id,
        token_hash=token_hash,
        expires_at=_now() + timedelta(hours=24),
    ))
    await db.commit()
    return raw_token


async def get_user_by_id(db: AsyncSession, user_id: uuid.UUID) -> User:
    # Eager-load two levels: serialising roles and permissions outside the
    # greenlet would otherwise raise MissingGreenlet, and lazy loading here
    # means one query per role.
    result = await db.execute(
        select(User)
        .options(
            selectinload(User.user_roles)
            .selectinload(UserRole.role)
            .selectinload(Role.role_permissions)
            .selectinload(RolePermission.permission)
        )
        .where(User.id == user_id, User.deleted_at.is_(None))
    )
    user = result.scalar_one_or_none()
    if not user:
        raise exc.auth_user_not_found()
    return user


def collect_permissions(user: User) -> list[str]:
    """Flatten a user's role permissions into sorted, unique slugs."""
    slugs: set[str] = set()
    for ur in user.user_roles or []:
        role = getattr(ur, "role", None)
        if role is None or not getattr(role, "is_active", True):
            continue
        for rp in role.role_permissions or []:
            perm = getattr(rp, "permission", None)
            if perm is not None:
                slugs.add(perm.slug)
    return sorted(slugs)


async def accept_invitation(db: AsyncSession, token: str, new_password: str) -> None:
    token_hash = sha256_hex(token)
    from app.models.user import UserInvitation
    result = await db.execute(
        select(UserInvitation).where(
            UserInvitation.token_hash == token_hash,
            UserInvitation.used_at.is_(None),
        )
    )
    invitation = result.scalar_one_or_none()

    if not invitation:
        raise exc.auth_invalid_invitation_token()

    if invitation.expires_at < _now():
        raise exc.auth_invitation_expired()

    # Get user
    user_result = await db.execute(select(User).where(User.id == invitation.user_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise exc.auth_user_not_found()

    _reject_if_account_disabled(user)

    # Update user: set password, activate, verify
    user.password_hash = hash_password(new_password)
    user.status = "active"
    user.is_verified = True

    # Mark invitation as used
    invitation.used_at = _now()

    await db.commit()


async def lookup_user_invitation(db: AsyncSession, token: str) -> tuple[User, datetime]:
    """Read-only lookup for /accept-invitation (polesan-undangan §3): same

    validity rules as accept_invitation (unused + unexpired), same error
    codes on failure — no enumeration beyond what accept-invitation already
    reveals (used/unknown both read as AUTH_INVALID_INVITATION_TOKEN; only
    expired gets its own code, exactly like accept_invitation). The raw
    token is hashed immediately and never logged. Returns (user, expires_at).
    """
    token_hash = sha256_hex(token)
    from app.models.user import UserInvitation

    result = await db.execute(
        select(UserInvitation).where(
            UserInvitation.token_hash == token_hash,
            UserInvitation.used_at.is_(None),
        )
    )
    invitation = result.scalar_one_or_none()

    if not invitation:
        raise exc.auth_invalid_invitation_token()

    if invitation.expires_at < _now():
        raise exc.auth_invitation_expired()

    user_result = await db.execute(select(User).where(User.id == invitation.user_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise exc.auth_user_not_found()
    # An account the admin disabled cannot accept (see _reject_if_account_disabled),
    # so the lookup must not reveal its name/email either: read as an unusable link.
    if user.status in ("inactive", "suspended"):
        raise exc.auth_invalid_invitation_token()

    return user, invitation.expires_at


async def validate_user_invitation_token(db: AsyncSession, token: str) -> uuid.UUID | None:
    """Read-only check before sending the browser to Google (undangan-google.md

    §Backend point 1, kind=account): is this invitation still usable? The real,
    race-safe check happens again in accept_invitation_google with a row lock.
    """
    from app.models.user import UserInvitation

    token_hash = sha256_hex(token)
    inv = (
        await db.execute(
            select(UserInvitation).where(
                UserInvitation.token_hash == token_hash, UserInvitation.used_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if inv is None or inv.expires_at < _now():
        return None
    return inv.id


async def accept_invitation_google(db: AsyncSession, invitation_id: uuid.UUID, email: str, oauth_id: str) -> User:
    """Accept a coach/pegawai (UserInvitation) invite with Google (undangan-google.md

    §Backend point 2, kind=account): the invited user must be the token's user —
    activate, verify, link the Google id, mark the invitation used, one commit.
    Raises oauth.InviteEmailMismatch before anything is touched when the Google
    account's email isn't the invited user's email.
    """
    from app.api.v1.auth.oauth import InviteEmailMismatch
    from app.models.user import UserInvitation

    inv = (
        await db.execute(
            select(UserInvitation).where(UserInvitation.id == invitation_id).with_for_update()
        )
    ).scalar_one_or_none()
    if inv is None or inv.used_at is not None:
        raise exc.auth_invalid_invitation_token()
    if inv.expires_at < _now():
        raise exc.auth_invitation_expired()

    user = (await db.execute(select(User).where(User.id == inv.user_id).with_for_update())).scalar_one_or_none()
    if not user:
        raise exc.auth_user_not_found()
    if email != user.email.strip().lower():
        raise InviteEmailMismatch(user.email)

    _reject_if_account_disabled(user)

    user.status = "active"
    user.is_verified = True
    user.oauth_provider = "google"
    user.oauth_id = oauth_id
    inv.used_at = _now()
    await db.commit()
    await db.refresh(user)
    return user
