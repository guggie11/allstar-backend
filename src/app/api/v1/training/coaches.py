"""Manajemen coach (design v3, board 10).

Rules:
- Adding a coach creates (or links) the user account and invites it, in the
  same transaction as the profile.
- The position decides the role: Head Coach -> head-coach, Coach and Asisten
  -> coach. Other roles the account holds (e.g. super-admin) are untouched.
- One class level, one lead coach: giving a coach a level takes it from
  whoever led it.
- A coach who still leads a level cannot be deleted; switch them off instead.
- Nobody changes their own position or deletes their own profile: a Head
  Coach demoting themselves would lock themselves out of this page.
- An existing account is only turned into a coach when it holds nothing but
  the standard and coach roles; an admin account is managed under Users. Its
  owner is told, in the same transaction.
"""
import os
import uuid
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException
from app.models.coach import CoachCertification, CoachProfile
from app.models.notification import Notification
from app.models.rbac import Role, UserRole
from app.models.training import ClassLevel, ClassLevelCoach, Program, TrainingDiscipline
from app.models.user import User, UserInvitation

ROLE_FOR = {"head_coach": "head-coach", "coach": "coach", "assistant": "coach"}
COACH_ROLES = ("head-coach", "coach")
#: Roles an existing account may hold and still be linked from this page.
LINKABLE_ROLES = {"user", *COACH_ROLES}
INVITE_DAYS = 7


POSITION_LABEL = {"head_coach": "Head Coach", "coach": "Coach", "assistant": "Asisten"}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _error(code: str, message: str, status: int) -> AppException:
    return AppException(code=code, message=message, status_code=status)


async def _levels_led(db: AsyncSession, coach_profile_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Class levels each coach profile has (class_level_coaches, decision 2).

    Keyed by coach_profile_id, not user_id: a level's coach list is now a
    many-to-many on CoachProfile, so there is no single "head coach" left to
    key by user.
    """
    rows = await db.execute(
        select(ClassLevelCoach.coach_profile_id, ClassLevelCoach.class_level_id)
        .join(ClassLevel, ClassLevel.id == ClassLevelCoach.class_level_id)
        .where(ClassLevelCoach.coach_profile_id.in_(coach_profile_ids))
        .order_by(ClassLevel.order_index)
    )
    out: dict[uuid.UUID, list[uuid.UUID]] = {}
    for coach_profile_id, level_id in rows:
        out.setdefault(coach_profile_id, []).append(level_id)
    return out


def _response(row: CoachProfile, levels: list[uuid.UUID]) -> dict:
    user = row.user
    return {
        "id": row.id,
        "user_id": row.user_id,
        "name": user.name,
        "email": user.email,
        "avatar": user.avatar,
        "account_status": user.status,
        "account_deleted": user.deleted_at is not None,
        "position": row.position,
        "status": row.status,
        "specialization": row.specialization,
        "phone": row.phone,
        "experience": row.experience,
        "bio": row.bio,
        "joined_year": row.joined_year,
        "is_public": row.is_public,
        "public_order": row.public_order,
        "discipline_ids": [d.id for d in row.disciplines],
        "program_ids": [p.id for p in row.programs],
        "level_ids": levels,
        "certifications": list(row.certifications),
        "note": row.note,
        "assisted_level_ids": [lv.id for lv in row.assisted_levels],
    }


async def _get(db: AsyncSession, coach_id: uuid.UUID) -> CoachProfile:
    row = (
        await db.execute(select(CoachProfile).where(CoachProfile.id == coach_id))
    ).scalar_one_or_none()
    if row is None:
        raise _error("NOT_FOUND", "Coach tidak ditemukan", 404)
    return row


async def lock_public_coaches(db: AsyncSession) -> list[CoachProfile]:
    """Lock every publicly-shown coach row before computing public_order.

    Three call sites touch the public set and its ordering: set_public_order,
    update_coach (turning a coach public), and delete_user's cleanup. All of
    them lock this same `WHERE is_public FOR UPDATE ORDER BY id` first and
    write second, so two of them running at once serialize through identical
    row locks taken in identical (id) order instead of deadlocking or
    computing public_order from a set the other is about to change.
    """
    return (
        (
            await db.execute(
                select(CoachProfile)
                .where(CoachProfile.is_public.is_(True))
                .order_by(CoachProfile.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )


async def read(db: AsyncSession, coach_id: uuid.UUID) -> dict:
    db.expire_all()  # pick up level and role changes made in this request
    row = await _get(db, coach_id)
    return _response(row, (await _levels_led(db, [row.id])).get(row.id, []))


async def list_coaches(db: AsyncSession) -> list[dict]:
    rows = list(
        (
            await db.execute(
                select(CoachProfile).join(User, User.id == CoachProfile.user_id)
                .order_by(User.name)
            )
        ).scalars()
    )
    # Head Coach first, then by name.
    rows.sort(key=lambda r: (r.position != "head_coach", r.user.name.lower()))
    led = await _levels_led(db, [r.id for r in rows])
    return [_response(r, led.get(r.id, [])) for r in rows]


async def _set_role(db: AsyncSession, user_id: uuid.UUID, position: str | None) -> None:
    """Give the account the role its position needs, dropping the other coach role.

    position None removes both coach roles (the profile is being deleted).
    """
    roles = {
        r.slug: r
        for r in (await db.execute(select(Role).where(Role.slug.in_(COACH_ROLES)))).scalars()
    }
    wanted = ROLE_FOR.get(position) if position else None
    if wanted and wanted not in roles:
        raise _error("ROLES_NOT_FOUND", f"Peran {wanted} belum ada", 500)
    held = {
        ur.role_id: ur
        for ur in (
            await db.execute(
                select(UserRole).where(
                    UserRole.user_id == user_id,
                    UserRole.role_id.in_([r.id for r in roles.values()]),
                )
            )
        ).scalars()
    }
    for slug, role in roles.items():
        if slug == wanted and role.id not in held:
            db.add(UserRole(user_id=user_id, role_id=role.id))
        elif slug != wanted and role.id in held:
            await db.delete(held[role.id])


async def _refs(db, model, ids: list[uuid.UUID], label: str) -> list:
    unique = list(dict.fromkeys(ids))
    found = (await db.execute(select(model).where(model.id.in_(unique)))).scalars().all()
    if len(found) != len(unique):
        raise _error("VALIDATION_ERROR", f"Ada {label} yang tidak ditemukan", 422)
    by_id = {r.id: r for r in found}
    return [by_id[i] for i in unique]


async def create(db: AsyncSession, payload, actor_name: str | None = None) -> tuple[uuid.UUID, str | None, bool]:
    """Returns the profile id, the raw invitation token for a new account, and
    whether an existing account was linked."""
    email = payload.email.strip().lower()
    user = (
        await db.execute(
            select(User).where(func.lower(User.email) == email, User.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    token = None
    if user is None:
        user = User(id=uuid.uuid4(), name=payload.name.strip(), email=email, status="pending",
                    is_verified=False, password_hash=None)
        db.add(user)
        await db.flush()
        token = os.urandom(32).hex()
        db.add(UserInvitation(
            id=uuid.uuid4(), user_id=user.id,
            token_hash=sha256(token.encode()).hexdigest(),
            expires_at=_now() + timedelta(days=INVITE_DAYS),
        ))
    else:
        taken = await db.execute(select(CoachProfile.id).where(CoachProfile.user_id == user.id))
        if taken.first() is not None:
            raise _error("CONFLICT", f"{user.name} sudah terdaftar sebagai coach", 409)
        held = set(
            (
                await db.execute(
                    select(Role.slug).join(UserRole, UserRole.role_id == Role.id)
                    .where(UserRole.user_id == user.id)
                )
            ).scalars()
        )
        if held - LINKABLE_ROLES:
            raise _error(
                "CONFLICT",
                "Akun dengan email ini dikelola admin. Jadikan coach lewat menu Users oleh admin.",
                409,
            )
        db.add(Notification(
            user_id=user.id,
            title="Anda ditambahkan sebagai coach",
            message=f"Akun Anda ditambahkan sebagai {POSITION_LABEL[payload.position]}"
            + (f" oleh {actor_name}" if actor_name else "") + ".",
            type="info",
            link="/coaches",
        ))

    row = CoachProfile(
        id=uuid.uuid4(), user_id=user.id, position=payload.position, status=payload.status,
        specialization=payload.specialization, phone=payload.phone, experience=payload.experience,
        bio=payload.bio, joined_year=payload.joined_year or _now().year,
    )
    db.add(row)
    await _set_role(db, user.id, payload.position)
    await db.commit()
    return row.id, token, token is None


async def update_coach(db: AsyncSession, coach_id: uuid.UUID, payload, actor_id: uuid.UUID) -> dict:
    """Returns the old values of what changed, for the audit log."""
    row = await _get(db, coach_id)
    fields = payload.model_fields_set
    before = {"position": row.position, "status": row.status, "is_public": row.is_public,
              "level_ids": [str(i) for i in (await _levels_led(db, [row.id])).get(row.id, [])]}

    if "position" in fields and payload.position and payload.position != row.position:
        if actor_id == row.user_id:
            raise _error("CONFLICT", "Peran sendiri tidak bisa diubah. Minta Head Coach lain atau admin.", 409)
        if payload.position == "assistant":
            # Evaluate the FINAL set of levels this coach will hold, not the
            # one before this same request's level_ids is applied below —
            # {position: assistant, level_ids: []} in one body must pass.
            final_led = (
                payload.level_ids
                if payload.level_ids is not None
                else (await _levels_led(db, [row.id])).get(row.id, [])
            )
            if final_led:
                raise _error(
                    "ASSISTANT_CANNOT_LEAD",
                    "Asisten tidak bisa memegang level utama. Pindahkan level ke coach lain dulu.",
                    409,
                )
        old_position = row.position
        row.position = payload.position
        await _set_role(db, row.user_id, payload.position)
        if old_position == "assistant" and payload.position != "assistant":
            row.assisted_levels = []
    if "name" in fields and payload.name:
        row.user.name = payload.name.strip()
    for key in ("status", "specialization", "phone", "experience", "bio", "joined_year", "is_public", "note"):
        if key in fields and not (key in ("status", "is_public") and getattr(payload, key) is None):
            setattr(row, key, getattr(payload, key))
    if "is_public" in fields and payload.is_public is not None:
        if payload.is_public and row.user.deleted_at is not None:
            raise _error(
                "COACH_ACCOUNT_DELETED",
                "Akun coach ini sudah dihapus, tidak bisa ditampilkan di halaman publik.",
                409,
            )
        if not payload.is_public:
            row.public_order = 0
        elif row.public_order == 0:  # newly shown: goes to the end
            locked = await lock_public_coaches(db)
            top = max((r.public_order for r in locked), default=0)
            row.public_order = top + 1
    if payload.discipline_ids is not None:
        row.disciplines = await _refs(db, TrainingDiscipline, payload.discipline_ids, "disiplin")
    if payload.program_ids is not None:
        row.programs = await _refs(db, Program, payload.program_ids, "program")
    if payload.level_ids is not None:
        levels = await _refs(db, ClassLevel, payload.level_ids, "level")
        wanted = {lv.id for lv in levels}
        # This coach's own set of levels is replaced; other coaches already
        # on those levels are untouched (decision 2: more than one coach per
        # level, so giving a level to this coach no longer takes it from
        # anyone else).
        await db.execute(
            delete(ClassLevelCoach).where(
                ClassLevelCoach.coach_profile_id == row.id, ClassLevelCoach.class_level_id.not_in(wanted or [uuid.uuid4()])
            )
        )
        if wanted:
            existing = set(
                (
                    await db.execute(
                        select(ClassLevelCoach.class_level_id).where(
                            ClassLevelCoach.coach_profile_id == row.id,
                            ClassLevelCoach.class_level_id.in_(wanted),
                        )
                    )
                ).scalars()
            )
            new_levels = wanted - existing
            if new_levels:
                tops = dict(
                    (
                        await db.execute(
                            select(ClassLevelCoach.class_level_id, func.max(ClassLevelCoach.position))
                            .where(ClassLevelCoach.class_level_id.in_(new_levels))
                            .group_by(ClassLevelCoach.class_level_id)
                        )
                    ).all()
                )
                for level_id in new_levels:
                    db.add(ClassLevelCoach(
                        class_level_id=level_id, coach_profile_id=row.id,
                        position=tops.get(level_id, 0) + 1,
                    ))
    if payload.assisted_level_ids is not None:
        effective_position = payload.position if ("position" in fields and payload.position) else row.position
        if effective_position != "assistant":
            raise _error("ASSIST_ONLY_FOR_ASSISTANT", "Level yang didampingi hanya untuk posisi Asisten", 422)
        row.assisted_levels = await _refs(db, ClassLevel, payload.assisted_level_ids, "level")
    await db.commit()
    return before


async def delete_coach(db: AsyncSession, coach_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    row = await _get(db, coach_id)
    if actor_id == row.user_id:
        raise _error("CONFLICT", "Profil coach sendiri tidak bisa dihapus.", 409)
    led = (await _levels_led(db, [row.id])).get(row.id, [])
    if led:
        raise _error(
            "CONFLICT",
            "Coach ini masih memegang level. Pindahkan levelnya ke coach lain dulu, atau nonaktifkan saja.",
            409,
        )
    # The account stays (it may hold other roles); it just stops being a coach.
    await _set_role(db, row.user_id, None)
    await db.delete(row)
    await db.commit()


async def add_certification(db: AsyncSession, coach_id: uuid.UUID, payload) -> None:
    await _get(db, coach_id)
    db.add(CoachCertification(id=uuid.uuid4(), coach_id=coach_id, name=payload.name.strip(),
                              valid_until=payload.valid_until))
    await db.commit()


async def delete_certification(db: AsyncSession, coach_id: uuid.UUID, cert_id: uuid.UUID) -> None:
    cert = await db.get(CoachCertification, cert_id)
    if cert is None or cert.coach_id != coach_id:
        raise _error("NOT_FOUND", "Sertifikat tidak ditemukan", 404)
    await db.delete(cert)
    await db.commit()


async def set_public_order(db: AsyncSession, coach_ids: list[uuid.UUID]) -> None:
    """Number the public coaches 1..n in the order given, in one transaction."""
    locked = await lock_public_coaches(db)
    public = {r.id: r for r in locked}
    if len(set(coach_ids)) != len(coach_ids) or set(coach_ids) != set(public):
        raise _error("VALIDATION_ERROR", "Urutan harus memuat setiap coach yang tampil, sekali", 422)
    deleted = [r for r in public.values() if r.user.deleted_at is not None]
    if deleted:
        raise _error(
            "COACH_ACCOUNT_DELETED",
            "Akun coach ini sudah dihapus, tidak bisa ditampilkan di halaman publik.",
            409,
        )
    for i, cid in enumerate(coach_ids, start=1):
        public[cid].public_order = i
    await db.commit()
