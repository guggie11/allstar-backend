"""User management business logic service."""
import os
import uuid
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.training.coaches import lock_public_coaches
from app.core.exceptions import AppException
from app.models.coach import CoachProfile
from app.models.rbac import Role, UserRole
from app.models.staff import StaffMember
from app.models.token import RefreshToken
from app.models.user import User, UserInvitation


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _revoke_active_refresh_tokens(db: AsyncSession, user_ids) -> None:
    """Kill every live session for these users (one or many).

    Shared by update_status and bulk_update_status — the same action for one
    account or a batch of them.
    """
    ids = list(user_ids)
    if not ids:
        return
    await db.execute(
        sa_update(RefreshToken)
        .where(RefreshToken.user_id.in_(ids), RefreshToken.revoked_at.is_(None))
        .values(revoked_at=_now())
    )


async def _get_user_with_roles(db: AsyncSession, user_id: uuid.UUID) -> User:
    result = await db.execute(
        select(User)
        .options(
            selectinload(User.user_roles).selectinload(UserRole.role)
        )
        .where(User.id == user_id, User.deleted_at.is_(None))
    )
    user = result.scalar_one_or_none()
    if not user:
        raise AppException(code="USERS_NOT_FOUND", message="User tidak ditemukan", status_code=404)
    return user


async def list_users(
    db: AsyncSession,
    page: int = 1,
    per_page: int = 10,
    search: str | None = None,
    status: str | None = None,
    role_id: uuid.UUID | None = None,
) -> tuple[list[User], int]:
    query = (
        select(User)
        .options(selectinload(User.user_roles).selectinload(UserRole.role))
        .where(User.deleted_at.is_(None))
    )
    count_query = select(func.count()).select_from(User).where(User.deleted_at.is_(None))

    if search:
        ilike_expr = f"%{search}%"
        query = query.where(or_(User.name.ilike(ilike_expr), User.email.ilike(ilike_expr)))
        count_query = count_query.where(or_(User.name.ilike(ilike_expr), User.email.ilike(ilike_expr)))

    if status:
        query = query.where(User.status == status)
        count_query = count_query.where(User.status == status)

    if role_id:
        query = query.join(UserRole, UserRole.user_id == User.id).where(UserRole.role_id == role_id)
        count_query = count_query.join(UserRole, UserRole.user_id == User.id).where(UserRole.role_id == role_id)

    total_result = await db.execute(count_query)
    total = total_result.scalar_one()

    query = query.order_by(User.created_at.desc()).offset((page - 1) * per_page).limit(per_page)
    result = await db.execute(query)
    users = result.scalars().all()
    return list(users), total


async def create_user(
    db: AsyncSession,
    name: str,
    email: str,
    role_ids: list[uuid.UUID],
) -> tuple[User, str]:
    # Check email uniqueness
    result = await db.execute(select(User).where(User.email == email))
    if result.scalar_one_or_none():
        raise AppException(code="USERS_EMAIL_ALREADY_EXISTS", message="Email sudah terdaftar", status_code=409)

    user = User(
        id=uuid.uuid4(),
        name=name,
        email=email,
        status="pending",
        is_verified=False,
        password_hash=None,
    )
    db.add(user)
    await db.flush()

    # Assign roles
    for rid in role_ids:
        role_res = await db.execute(select(Role).where(Role.id == rid))
        role = role_res.scalar_one_or_none()
        if not role:
            raise AppException(code="ROLES_NOT_FOUND", message=f"Role {rid} tidak ditemukan", status_code=404)
        ur = UserRole(user_id=user.id, role_id=rid)
        db.add(ur)

    # Generate invitation token
    raw_token = os.urandom(32).hex()
    token_hash = sha256(raw_token.encode()).hexdigest()
    invitation = UserInvitation(
        id=uuid.uuid4(),
        user_id=user.id,
        token_hash=token_hash,
        expires_at=_now() + timedelta(days=7),
    )
    db.add(invitation)

    await db.commit()
    return await _get_user_with_roles(db, user.id), raw_token


async def update_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    name: str | None = None,
    email: str | None = None,
) -> User:
    user = await _get_user_with_roles(db, user_id)

    if name is not None:
        user.name = name

    if email is not None and email != user.email:
        # Check uniqueness
        result = await db.execute(select(User).where(User.email == email, User.id != user_id))
        if result.scalar_one_or_none():
            raise AppException(code="USERS_EMAIL_ALREADY_EXISTS", message="Email sudah digunakan", status_code=409)
        user.email = email

    await db.commit()
    return await _get_user_with_roles(db, user_id)


async def delete_user(db: AsyncSession, user_id: uuid.UUID) -> dict:
    """Soft delete a user, and clean up what their account was linked to.

    A deleted account's coach profile must not keep showing on the public
    landing page, and any pegawai (staff) row pointing at it must lose the
    link rather than the whole record — the staff entry stays, now "tanpa
    akun". Returns the cleanup facts for the caller's audit entry.
    """
    user = await _get_user_with_roles(db, user_id)

    # Check if super-admin
    for ur in user.user_roles:
        if ur.role.slug == "super-admin":
            raise AppException(
                code="USERS_CANNOT_DELETE_SUPER_ADMIN",
                message="Super admin tidak dapat dihapus",
                status_code=400,
            )

    # Soft delete
    user.deleted_at = _now()

    # Revoke all refresh tokens
    await db.execute(
        sa_update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=_now())
    )

    # Hide the coach profile (if any) from the public landing page and
    # renumber whoever else was public, keeping their relative order.
    coach_hidden = False
    coach = (
        await db.execute(select(CoachProfile).where(CoachProfile.user_id == user_id))
    ).scalar_one_or_none()
    if coach is not None:
        coach_hidden = coach.is_public
        if coach_hidden:
            # Lock the whole public set (including this row) in the same
            # `FOR UPDATE ORDER BY id` as set_public_order/update_coach,
            # before anything is written, so a concurrent reorder serializes
            # against this delete instead of racing it.
            locked = await lock_public_coaches(db)
        coach.is_public = False
        coach.public_order = 0
        if coach_hidden:
            remaining = sorted(
                (r for r in locked if r.id != coach.id), key=lambda r: r.public_order
            )
            for order, row in enumerate(remaining, start=1):
                row.public_order = order

    # Unlink staff rows that pointed at this account; the pegawai stays.
    unlink_result = await db.execute(
        sa_update(StaffMember).where(StaffMember.user_id == user_id).values(user_id=None)
    )
    staff_unlinked = unlink_result.rowcount or 0

    await db.commit()
    return {"coach_hidden": coach_hidden, "staff_unlinked": staff_unlinked}


async def update_status(db: AsyncSession, user_id: uuid.UUID, status: str) -> User:
    user = await _get_user_with_roles(db, user_id)

    # Reject changing super admin status
    for ur in user.user_roles:
        if ur.role.slug == "super-admin":
            raise AppException(
                code="USERS_CANNOT_CHANGE_SUPER_ADMIN_STATUS",
                message="Status super admin tidak dapat diubah",
                status_code=400,
            )

    valid_statuses = {"pending", "active", "inactive", "suspended"}
    if status not in valid_statuses:
        raise AppException(code="VALIDATION_ERROR", message=f"Status tidak valid: {status}", status_code=400)

    user.status = status

    if status in ("inactive", "suspended"):
        # D6: a switched-off account keeps no session alive — same cleanup
        # as deleting the user.
        await _revoke_active_refresh_tokens(db, [user_id])

    await db.commit()
    return await _get_user_with_roles(db, user_id)


async def assign_roles(db: AsyncSession, user_id: uuid.UUID, role_ids: list[uuid.UUID]) -> User:
    # Verify user exists (raises USERS_NOT_FOUND if not)
    await _get_user_with_roles(db, user_id)
    for rid in role_ids:
        role_res = await db.execute(select(Role).where(Role.id == rid))
        role = role_res.scalar_one_or_none()
        if not role:
            raise AppException(code="ROLES_NOT_FOUND", message=f"Role {rid} tidak ditemukan", status_code=404)

    # Remove existing user_roles
    existing_urs = await db.execute(select(UserRole).where(UserRole.user_id == user_id))
    for ur in existing_urs.scalars().all():
        await db.delete(ur)

    # Add new user_roles
    for rid in role_ids:
        ur = UserRole(user_id=user_id, role_id=rid)
        db.add(ur)

    await db.commit()
    return await _get_user_with_roles(db, user_id)


async def import_users(db: AsyncSession, raw: bytes) -> dict:
    """Create users from a CSV, reporting each row's outcome.

    Deliberately row-by-row: one malformed line in fifty must not discard the
    other forty-nine, and the operator needs to know which lines failed and
    why rather than just "import failed".
    """
    import csv
    import io
    import re
    import secrets

    from app.core.security import hash_password

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise AppException(
            code="USERS_IMPORT_NOT_UTF8",
            message="File harus berformat UTF-8",
            status_code=400,
        ) from exc

    reader = csv.DictReader(io.StringIO(text))
    headers = {(h or "").strip().lower() for h in (reader.fieldnames or [])}
    if "email" not in headers:
        raise AppException(
            code="USERS_IMPORT_MISSING_EMAIL_COLUMN",
            message="CSV harus memiliki kolom 'email'",
            status_code=400,
        )

    email_re = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    created = 0
    errors: list[dict] = []

    # Line 1 is the header, so data starts at 2 — the number the operator
    # sees in their spreadsheet.
    for line_no, row in enumerate(reader, start=2):
        email = (row.get("email") or "").strip().lower()
        name = (row.get("name") or "").strip()

        if not email:
            errors.append({"row": line_no, "reason": "Email kosong"})
            continue
        if not email_re.match(email):
            errors.append({"row": line_no, "reason": f"Email tidak valid: {email}"})
            continue

        existing = await db.execute(select(User).where(User.email == email))
        if existing.scalar_one_or_none() is not None:
            errors.append({"row": line_no, "reason": f"Email sudah terdaftar: {email}"})
            continue

        db.add(
            User(
                id=uuid.uuid4(),
                name=name or email.split("@")[0],
                email=email,
                # No usable password: the account starts pending and the user
                # sets their own via the invitation flow.
                password_hash=hash_password(secrets.token_urlsafe(32)),
                status="pending",
                is_verified=False,
            )
        )
        await db.flush()
        created += 1

    await db.commit()
    return {"created": created, "failed": len(errors), "errors": errors}


async def upload_avatar(
    db: AsyncSession,
    user_id: uuid.UUID,
    file_data: bytes,
    ext: str,
) -> User:
    user = await _get_user_with_roles(db, user_id)

    # Ensure directory exists
    avatar_dir = Path("static/avatars")
    avatar_dir.mkdir(parents=True, exist_ok=True)

    filename = f"{user_id}.{ext}"
    filepath = avatar_dir / filename

    with open(filepath, "wb") as f:
        f.write(file_data)

    user.avatar = f"/static/avatars/{filename}"
    await db.commit()
    return await _get_user_with_roles(db, user_id)
