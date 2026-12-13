"""Role business logic service."""
import logging
import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.rbac import Permission, Role, RolePermission, UserRole

# The slug column's width. Bounding the name is not enough: some characters
# grow when lowercased ("İ" -> "i" + U+0307), so a 100-character name could
# still produce a 199-character slug and a 500 on PostgreSQL.
SLUG_MAX_LENGTH = Role.__table__.c.slug.type.length


def _slugify(name: str) -> str:
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    # Cut before the final strip so a cut at a word break leaves no "-".
    return slug.strip("-")[:SLUG_MAX_LENGTH].strip("-")


logger = logging.getLogger(__name__)

_DUPLICATE = "Role dengan nama ini sudah ada"


def _slug_for(name: str) -> str:
    """The slug, refused when nothing is left of the name.

    "!!!" (or a name with no Latin letters or digits) slugifies to "": the
    first such role took slug "" and every later one was refused as already
    existing, which said nothing about the real problem.
    """
    slug = _slugify(name)
    if not slug:
        raise AppException(
            code="VALIDATION_ERROR",
            message="Nama role harus mengandung huruf (a-z) atau angka",
            status_code=400,
        )
    return slug


async def _write_or_conflict(db: AsyncSession, *steps) -> None:
    """Run the flush/commit that writes a slug checked free a moment ago.

    The SELECT before it is a fast path for a clear message: two requests can
    both pass it. The unique constraint decides, and the loser gets 409.
    Any other integrity failure (a permission or the source role deleted while
    a copy is written) is a different race and says so: the name is free.
    """
    try:
        for step in steps:
            await step()
    except IntegrityError as exc:
        await db.rollback()
        logger.warning("role write lost a race: %s", exc.orig, exc_info=True)
        if is_unique_violation(exc):
            raise AppException(
                code="ROLES_SLUG_ALREADY_EXISTS", message=_DUPLICATE, status_code=409
            ) from None
        raise AppException(
            code="CONFLICT",
            message="Data terkait berubah saat menyimpan; muat ulang lalu coba lagi",
            status_code=409,
        ) from None


async def list_roles(
    db: AsyncSession,
    page: int = 1,
    per_page: int = 10,
    is_active: bool | None = None,
) -> tuple[list[Role], int]:
    query = select(Role)
    count_query = select(func.count()).select_from(Role)

    if is_active is not None:
        query = query.where(Role.is_active == is_active)
        count_query = count_query.where(Role.is_active == is_active)

    total_result = await db.execute(count_query)
    total = total_result.scalar_one()

    query = query.order_by(Role.created_at).offset((page - 1) * per_page).limit(per_page)
    result = await db.execute(query)
    roles = result.scalars().all()

    # Attach how many users hold each role. One aggregate query for the page,
    # not one per row — and a real number rather than the schema default,
    # which would silently report 0 for every role.
    await _attach_user_counts(db, roles)
    return list(roles), total


async def _attach_user_counts(db: AsyncSession, roles) -> None:
    if not roles:
        return
    ids = [r.id for r in roles]
    rows = await db.execute(
        select(UserRole.role_id, func.count(UserRole.user_id))
        .where(UserRole.role_id.in_(ids))
        .group_by(UserRole.role_id)
    )
    counts = dict(rows.all())
    for role in roles:
        role.user_count = counts.get(role.id, 0)


async def get_role(db: AsyncSession, role_id: uuid.UUID) -> Role:
    result = await db.execute(select(Role).where(Role.id == role_id))
    role = result.scalar_one_or_none()
    if not role:
        raise AppException(code="ROLES_NOT_FOUND", message="Role tidak ditemukan", status_code=404)
    return role


async def create_role(db: AsyncSession, name: str, description: str | None = None) -> Role:
    slug = _slug_for(name)
    # Check slug uniqueness
    existing = await db.execute(select(Role).where(Role.slug == slug))
    if existing.scalar_one_or_none():
        raise AppException(code="ROLES_SLUG_ALREADY_EXISTS", message=_DUPLICATE, status_code=409)

    role = Role(id=uuid.uuid4(), name=name, slug=slug, description=description, is_system=False, is_active=True)
    db.add(role)
    await _write_or_conflict(db, db.commit)
    await db.refresh(role)
    return role


def _reject_if_platform(role: Role) -> None:
    """Platform roles own the system and must stay immutable via the API.

    Hiding the button in the UI is cosmetic — anyone can still call the
    endpoint. If Super Admin's permissions were stripped, the deployment
    would lock itself out with no way back in.
    """
    if getattr(role, "kind", "custom") == "platform":
        raise AppException(
            code="ROLES_PLATFORM_ROLE_LOCKED",
            message="Platform role tidak dapat diubah atau dihapus",
            status_code=403,
        )


async def update_role(
    db: AsyncSession,
    role_id: uuid.UUID,
    name: str | None = None,
    description: str | None = None,
    is_active: bool | None = None,
) -> Role:
    role = await get_role(db, role_id)
    _reject_if_platform(role)

    if name is not None:
        if role.is_system:
            # System roles: only allow updating name display, not slug
            role.name = name
        else:
            slug = _slug_for(name)
            # Check uniqueness (excluding current)
            existing = await db.execute(select(Role).where(Role.slug == slug, Role.id != role_id))
            if existing.scalar_one_or_none():
                raise AppException(code="ROLES_SLUG_ALREADY_EXISTS", message=_DUPLICATE, status_code=409)
            role.name = name
            role.slug = slug

    if description is not None:
        role.description = description

    if is_active is not None:
        role.is_active = is_active

    await _write_or_conflict(db, db.commit)
    await db.refresh(role)
    return role


async def duplicate_role(db: AsyncSession, role_id: uuid.UUID, name: str) -> Role:
    """Copy a role along with every permission it grants.

    Building a near-identical role otherwise means re-ticking twenty boxes by
    hand. Platform roles are copyable — the lock protects the original, and a
    copy starts life as an ordinary custom role.
    """
    source = await get_role(db, role_id)

    slug = _slug_for(name)
    existing = await db.execute(select(Role).where(Role.slug == slug))
    if existing.scalar_one_or_none():
        raise AppException(
            code="ROLES_SLUG_ALREADY_EXISTS",
            message=_DUPLICATE,
            status_code=409,
        )

    copy = Role(
        id=uuid.uuid4(),
        name=name,
        slug=slug,
        description=source.description,
        is_system=False,
        is_active=True,
        kind="custom",
    )
    db.add(copy)
    # The INSERT, and so a lost slug race, surfaces at this flush.
    await _write_or_conflict(db, db.flush)

    rows = await db.execute(
        select(RolePermission.permission_id).where(RolePermission.role_id == source.id)
    )
    for (permission_id,) in rows.all():
        db.add(RolePermission(role_id=copy.id, permission_id=permission_id))

    await _write_or_conflict(db, db.commit)
    await db.refresh(copy)
    return copy


async def delete_role(db: AsyncSession, role_id: uuid.UUID) -> None:
    role = await get_role(db, role_id)
    _reject_if_platform(role)
    if role.is_system:
        raise AppException(
            code="ROLES_CANNOT_DELETE_SYSTEM_ROLE",
            message="Role sistem tidak dapat dihapus",
            status_code=400,
        )
    await db.delete(role)
    await db.commit()


async def get_role_permissions(db: AsyncSession, role_id: uuid.UUID) -> list[Permission]:
    # Verify role exists
    await get_role(db, role_id)

    result = await db.execute(
        select(Permission)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .where(RolePermission.role_id == role_id)
        .order_by(Permission.module, Permission.action)
    )
    return list(result.scalars().all())


async def assign_permissions(
    db: AsyncSession, role_id: uuid.UUID, permission_ids: list[uuid.UUID]
) -> list[Permission]:
    role = await get_role(db, role_id)
    # The dangerous one: stripping these would lock the deployment out.
    _reject_if_platform(role)

    # Validate permissions exist
    for pid in permission_ids:
        result = await db.execute(select(Permission).where(Permission.id == pid))
        perm = result.scalar_one_or_none()
        if not perm:
            raise AppException(
                code="PERMISSIONS_NOT_FOUND",
                message=f"Permission {pid} tidak ditemukan",
                status_code=404,
            )

    # Delete existing role_permissions
    existing = await db.execute(
        select(RolePermission).where(RolePermission.role_id == role.id)
    )
    for rp in existing.scalars().all():
        await db.delete(rp)

    # Re-insert
    for pid in permission_ids:
        rp = RolePermission(role_id=role.id, permission_id=pid)
        db.add(rp)

    await db.commit()

    return await get_role_permissions(db, role_id)
