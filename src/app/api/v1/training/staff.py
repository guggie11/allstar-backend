"""Pegawai (staff), design v6 board 5.4.

A pegawai has no account obligation: the "Email akun" field is optional.
It can link an *existing* account, or — like adding a Coach — an email
with no account yet gets one created for it: a pending, unverified
account plus an invitation, with the minimal "user" role (an admin grants
more later in Users & akses). Linking only accepts an account that is
active (not deleted), not a self-registered parent/athlete, and not
already tied to another staff member or to a coach profile.
"""
import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.account_invites import create_pending_account
from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.coach import CoachProfile
from app.models.rbac import Role, UserRole
from app.models.registration import RegistrantProfile
from app.models.staff import StaffDocument, StaffMember
from app.models.user import User

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
#: Role a brand-new account gets when created from this page (minimal).
NEW_ACCOUNT_ROLE = "user"


def _error(code: str, message: str, status: int) -> AppException:
    return AppException(code=code, message=message, status_code=status)


async def _get(db: AsyncSession, staff_id: uuid.UUID) -> StaffMember:
    row = await db.get(StaffMember, staff_id)
    if row is None:
        raise _error("NOT_FOUND", "Pegawai tidak ditemukan", 404)
    return row


async def _roles_of(db: AsyncSession, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
    if not user_ids:
        return {}
    rows = await db.execute(
        select(UserRole.user_id, Role.name)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id.in_(user_ids))
    )
    out: dict[uuid.UUID, list[str]] = {}
    for user_id, name in rows:
        out.setdefault(user_id, []).append(name)
    return out


def _response(
    row: StaffMember,
    role_names: list[str] | None = None,
    invite_sent: bool | None = None,
    invite_link: str | None = None,
) -> dict:
    account = None
    if row.user_id and row.user is not None:
        account = {
            "user_id": row.user_id,
            "email": row.user.email,
            "account_status": row.user.status,
            "role_names": role_names or [],
            "deleted": row.user.deleted_at is not None,
        }
    return {
        "id": row.id,
        "name": row.name,
        "job": row.job,
        "duties": row.duties,
        "phone": row.phone,
        "work_hours": row.work_hours,
        "status": row.status,
        "joined_year": row.joined_year,
        "note": row.note,
        "documents": list(row.documents),
        "account": account,
        "invite_sent": invite_sent,
        "invite_link": invite_link,
    }


async def read(db: AsyncSession, staff_id: uuid.UUID) -> dict:
    db.expire_all()  # pick up account changes made earlier in this request
    row = await _get(db, staff_id)
    roles = await _roles_of(db, [row.user_id] if row.user_id else [])
    return _response(row, roles.get(row.user_id, []) if row.user_id else [])


async def list_staff(db: AsyncSession) -> list[dict]:
    rows = list((await db.execute(select(StaffMember).order_by(StaffMember.name))).scalars())
    roles = await _roles_of(db, [r.user_id for r in rows if r.user_id])
    return [_response(r, roles.get(r.user_id, []) if r.user_id else []) for r in rows]


async def _grant_new_account_role(db: AsyncSession, user_id: uuid.UUID) -> None:
    role = (await db.execute(select(Role).where(Role.slug == NEW_ACCOUNT_ROLE))).scalar_one_or_none()
    if role is None:
        raise _error("ROLES_NOT_FOUND", f"Peran {NEW_ACCOUNT_ROLE} belum ada", 500)
    db.add(UserRole(user_id=user_id, role_id=role.id))


async def _link_account(
    db: AsyncSession, email: str, exclude_staff_id: uuid.UUID | None, name: str
) -> tuple[User | None, str | None]:
    """None input means "leave unset"; "" means "unlink". Anything else either
    matches an existing, non-deleted, non-registrant account free of other
    ties, or — if no account holds this email — creates one: a pending,
    unverified account with the minimal "user" role, invited exactly like a
    new Coach account. Returns (user_or_None, invitation_token_or_None); the
    token is only set for a brand-new account.

    The final uniqueness guarantee against two staff linking the same
    account is the database constraint on staff_members.user_id (see
    create()/update_staff()); this pre-check only turns the common case
    into a clean error instead of a 500. A race between two requests
    creating the SAME NEW email is guarded by users.email's unique index,
    caught below as a 409 (not a 500).
    """
    email = email.strip()
    if email == "":
        return None, None
    if not _EMAIL_RE.fullmatch(email):
        raise _error("VALIDATION_ERROR", "Format email tidak valid", 422)
    email = email.lower()
    user = (
        await db.execute(
            select(User).where(func.lower(User.email) == email, User.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if user is None:
        existing_deleted = (
            await db.execute(
                select(User.id).where(func.lower(User.email) == email, User.deleted_at.is_not(None))
            )
        ).first()
        if existing_deleted is not None:
            # The email belongs to a soft-deleted account: it cannot be
            # linked (deleted), and a fresh account can't reuse the email
            # either (users.email is unique) — same outward error as before.
            raise _error("ACCOUNT_NOT_FOUND", "Akun dengan email ini tidak ditemukan", 422)
        try:
            async with db.begin_nested():
                user, token = await create_pending_account(db, name.strip() or email, email)
                await _grant_new_account_role(db, user.id)
        except IntegrityError as exc:
            if not is_unique_violation(exc):
                raise
            raise _error(
                "CONFLICT", "Email ini baru saja dipakai akun lain, coba lagi", 409
            ) from None
        return user, token
    is_registrant = (
        await db.execute(select(RegistrantProfile.user_id).where(RegistrantProfile.user_id == user.id))
    ).first()
    if is_registrant is not None:
        raise _error("ACCOUNT_IS_REGISTRANT", "Akun ini adalah akun pendaftar, tidak bisa ditautkan", 422)
    is_coach = (
        await db.execute(select(CoachProfile.id).where(CoachProfile.user_id == user.id))
    ).first()
    if is_coach is not None:
        raise _error("ACCOUNT_TAKEN", "Akun ini sudah dipakai sebagai coach", 409)
    taken = await db.execute(
        select(StaffMember.id).where(
            StaffMember.user_id == user.id, StaffMember.id != (exclude_staff_id or uuid.uuid4())
        )
    )
    if taken.first() is not None:
        raise _error("ACCOUNT_TAKEN", "Akun ini sudah tertaut ke pegawai lain", 409)
    return user, None


async def create(db: AsyncSession, payload) -> tuple[uuid.UUID, str | None]:
    user, token = None, None
    if payload.account_email:
        user, token = await _link_account(db, payload.account_email, None, payload.name)
    row = StaffMember(
        id=uuid.uuid4(), name=payload.name.strip(), job=payload.job, duties=payload.duties,
        phone=payload.phone, work_hours=payload.work_hours, status=payload.status,
        joined_year=payload.joined_year, note=payload.note, user_id=user.id if user else None,
    )
    try:
        # The pre-check in _link_account has a race window (two requests both
        # pass it before either inserts); staff_members.user_id's unique
        # index is the real guarantee. The loser rolls back only its
        # SAVEPOINT, not the whole transaction, and gets the same 409.
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise _error("ACCOUNT_TAKEN", "Akun ini sudah tertaut ke pegawai lain", 409) from None
    await db.commit()
    return row.id, token


async def update_staff(db: AsyncSession, staff_id: uuid.UUID, payload) -> tuple[dict, str | None]:
    """Returns the field names that changed (for the audit log, no values)
    and the raw invitation token when the email linked a brand-new account."""
    row = await _get(db, staff_id)
    fields = payload.model_fields_set
    changed: dict[str, bool] = {}
    token = None

    if "name" in fields and payload.name:
        row.name = payload.name.strip()
        changed["name"] = True
    for key in ("job", "duties", "phone", "work_hours", "status", "joined_year", "note"):
        if key in fields:
            setattr(row, key, getattr(payload, key))
            changed[key] = True
    if "account_email" in fields:
        if payload.account_email is None or payload.account_email.strip() == "":
            row.user_id = None
        else:
            user, token = await _link_account(db, payload.account_email, staff_id, row.name)
            try:
                async with db.begin_nested():
                    row.user_id = user.id if user else None
                    await db.flush()
            except IntegrityError as exc:
                if not is_unique_violation(exc):
                    raise
                raise _error("ACCOUNT_TAKEN", "Akun ini sudah tertaut ke pegawai lain", 409) from None
        changed["account_email"] = True

    await db.commit()
    return changed, token


async def delete_staff(db: AsyncSession, staff_id: uuid.UUID) -> None:
    row = await _get(db, staff_id)
    await db.delete(row)
    await db.commit()


async def add_document(db: AsyncSession, staff_id: uuid.UUID, payload) -> None:
    await _get(db, staff_id)
    db.add(
        StaffDocument(id=uuid.uuid4(), staff_id=staff_id, name=payload.name.strip(),
                      valid_until=payload.valid_until)
    )
    await db.commit()


async def delete_document(db: AsyncSession, staff_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    doc = await db.get(StaffDocument, doc_id)
    if doc is None or doc.staff_id != staff_id:
        raise _error("NOT_FOUND", "Dokumen tidak ditemukan", 404)
    await db.delete(doc)
    await db.commit()
