"""Pegawai (staff), design v6 board 5.4.

A pegawai has no account obligation: this page can optionally link one to
an *existing* account, but it never creates one — that is Users & akses.
Linking only accepts an account that is active (not deleted), not a
self-registered parent/athlete, and not already tied to another staff
member or to a coach profile.
"""
import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.coach import CoachProfile
from app.models.rbac import Role, UserRole
from app.models.registration import RegistrantProfile
from app.models.staff import StaffDocument, StaffMember
from app.models.user import User

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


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


def _response(row: StaffMember, role_names: list[str] | None = None) -> dict:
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


async def _link_account(
    db: AsyncSession, email: str, exclude_staff_id: uuid.UUID | None
) -> User | None:
    """None input means "leave unset"; "" means "unlink". Anything else must
    match an existing, non-deleted, non-registrant account free of other ties.

    The final uniqueness guarantee is the database constraint on
    staff_members.user_id (see create()/update_staff()); this pre-check only
    turns the common case into a clean error instead of a 500.
    """
    email = email.strip()
    if email == "":
        return None
    if not _EMAIL_RE.fullmatch(email):
        raise _error("VALIDATION_ERROR", "Format email tidak valid", 422)
    user = (
        await db.execute(
            select(User).where(func.lower(User.email) == email.lower(), User.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if user is None:
        raise _error("ACCOUNT_NOT_FOUND", "Akun dengan email ini tidak ditemukan", 422)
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
    return user


async def create(db: AsyncSession, payload) -> uuid.UUID:
    user = None
    if payload.account_email:
        user = await _link_account(db, payload.account_email, None)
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
    return row.id


async def update_staff(db: AsyncSession, staff_id: uuid.UUID, payload) -> dict:
    """Returns the field names that changed, for the audit log (no values)."""
    row = await _get(db, staff_id)
    fields = payload.model_fields_set
    changed: dict[str, bool] = {}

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
            user = await _link_account(db, payload.account_email, staff_id)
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
    return changed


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
