"""Category business logic.

The interesting parts are the refusals: an immutable code, a parent that must
share the group, a cycle, a deprecation without a reason. Each exists because
the alternative corrupts reference data quietly.
"""
import logging
import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.category import Category, CategoryGroup
from app.schemas.category import (
    CreateCategoryGroupRequest,
    CreateCategoryRequest,
    UpdateCategoryGroupRequest,
    UpdateCategoryRequest,
)

logger = logging.getLogger(__name__)

# Column widths; a longer slug is a 500 on PostgreSQL.
CODE_MAX_LENGTH = Category.__table__.c.code.type.length
GROUP_CODE_MAX_LENGTH = CategoryGroup.__table__.c.code.type.length


def _slugify(value: str, max_length: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower().strip())
    # Cut before the final strip so a cut at a word break leaves no "-".
    return slug.strip("-")[:max_length].strip("-")


def _apply_clearable(target, payload, fields: tuple[str, ...]) -> None:
    """Nullable fields: an explicit null clears, an omitted field is left alone.

    Required columns keep the `is not None` check instead, so a null there is
    ignored rather than sent to a NOT NULL column.
    """
    for field in fields:
        if field in payload.model_fields_set:
            setattr(target, field, getattr(payload, field))


async def _commit_or_conflict(
    db: AsyncSession,
    *,
    duplicate: str,
    missing: str = "Data terkait berubah saat menyimpan; muat ulang lalu coba lagi",
) -> None:
    """Commit a new row whose code and references were checked a moment ago.

    The SELECTs above are a fast path for a clear message, not a guarantee:
    another request can insert the same code, or delete the group or parent,
    in between. The database decides, and the loser gets a 409 that says
    which race it lost instead of a 500.
    """
    try:
        await db.commit()
    except IntegrityError as exc:
        # The transaction is aborted; without a rollback the session is
        # unusable for whatever the caller does next.
        await db.rollback()
        # The client gets a clean answer; the server keeps the real error.
        logger.warning("create lost a race: %s", exc.orig, exc_info=True)
        message = duplicate if is_unique_violation(exc) else missing
        raise AppException(code="CONFLICT", message=message, status_code=409) from None


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------


async def list_groups(
    db: AsyncSession, is_active: bool | None = None
) -> list[CategoryGroup]:
    query = select(CategoryGroup).order_by(CategoryGroup.name)
    if is_active is not None:
        query = query.where(CategoryGroup.is_active == is_active)
    groups = list((await db.execute(query)).scalars().all())
    await _attach_counts(db, groups)
    return groups


async def _attach_counts(db: AsyncSession, groups: list[CategoryGroup]) -> None:
    """One aggregate query; a default of 0 would be a number that lies."""
    if not groups:
        return
    rows = (
        await db.execute(
            select(Category.group_id, func.count(Category.id))
            .where(Category.group_id.in_([g.id for g in groups]))
            .group_by(Category.group_id)
        )
    ).all()
    counts = dict(rows)
    for group in groups:
        group.category_count = counts.get(group.id, 0)


async def get_group(db: AsyncSession, group_id: uuid.UUID) -> CategoryGroup:
    group = (
        await db.execute(select(CategoryGroup).where(CategoryGroup.id == group_id))
    ).scalar_one_or_none()
    if group is None:
        raise AppException(
            code="NOT_FOUND", message="Category group tidak ditemukan", status_code=404
        )
    await _attach_counts(db, [group])
    return group


async def get_group_by_code(db: AsyncSession, code: str) -> CategoryGroup:
    group = (
        await db.execute(select(CategoryGroup).where(CategoryGroup.code == code))
    ).scalar_one_or_none()
    if group is None:
        raise AppException(
            code="NOT_FOUND",
            message=f"Category group '{code}' tidak ditemukan",
            status_code=404,
        )
    return group


async def create_group(
    db: AsyncSession, payload: CreateCategoryGroupRequest
) -> CategoryGroup:
    code = _slugify(payload.code or payload.name, GROUP_CODE_MAX_LENGTH)
    if not code:
        raise AppException(
            code="VALIDATION_ERROR",
            message="Code tidak boleh kosong",
            status_code=400,
        )

    existing = (
        await db.execute(select(CategoryGroup).where(CategoryGroup.code == code))
    ).scalar_one_or_none()
    if existing is not None:
        raise AppException(
            code="CONFLICT",
            message=f"Code '{code}' sudah dipakai group lain",
            status_code=409,
        )

    group = CategoryGroup(
        id=uuid.uuid4(),
        code=code,
        name=payload.name,
        description=payload.description,
        icon=payload.icon,
        color=payload.color,
        is_system=False,
        is_active=True,
    )
    db.add(group)
    await _commit_or_conflict(db, duplicate=f"Code '{code}' sudah dipakai group lain")
    await db.refresh(group)
    group.category_count = 0
    return group


async def update_group(
    db: AsyncSession, group_id: uuid.UUID, payload: UpdateCategoryGroupRequest
) -> CategoryGroup:
    """`code` is deliberately absent: other tables reference it."""
    group = await get_group(db, group_id)

    if payload.name is not None:
        group.name = payload.name
    if payload.is_active is not None:
        group.is_active = payload.is_active
    _apply_clearable(group, payload, ("description", "icon", "color"))

    await db.commit()
    await db.refresh(group)
    await _attach_counts(db, [group])
    return group


async def delete_group(db: AsyncSession, group_id: uuid.UUID) -> None:
    group = await get_group(db, group_id)

    if group.is_system:
        raise AppException(
            code="FORBIDDEN",
            message="Group bawaan sistem tidak bisa dihapus",
            status_code=403,
        )

    count = (
        await db.execute(
            select(func.count(Category.id)).where(Category.group_id == group_id)
        )
    ).scalar_one()
    if count:
        raise AppException(
            code="CONFLICT",
            message=(
                f"Group masih memiliki {count} kategori. "
                "Hapus atau pindahkan kategorinya terlebih dahulu."
            ),
            status_code=409,
        )

    await db.delete(group)
    await db.commit()


# ---------------------------------------------------------------------------
# Categories
# ---------------------------------------------------------------------------


async def get_category(db: AsyncSession, category_id: uuid.UUID) -> Category:
    row = (
        await db.execute(select(Category).where(Category.id == category_id))
    ).scalar_one_or_none()
    if row is None:
        raise AppException(
            code="NOT_FOUND", message="Kategori tidak ditemukan", status_code=404
        )
    return row


async def _assert_parent_is_valid(
    db: AsyncSession,
    group_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    moving_id: uuid.UUID | None = None,
) -> None:
    """A parent must share the group, and must not create a cycle."""
    if parent_id is None:
        return

    if moving_id is not None and parent_id == moving_id:
        raise AppException(
            code="VALIDATION_ERROR",
            message="Kategori tidak bisa menjadi induk dirinya sendiri",
            status_code=400,
        )

    parent = (
        await db.execute(select(Category).where(Category.id == parent_id))
    ).scalar_one_or_none()
    if parent is None:
        raise AppException(
            code="NOT_FOUND", message="Induk tidak ditemukan", status_code=404
        )
    if parent.group_id != group_id:
        raise AppException(
            code="VALIDATION_ERROR",
            message="Induk harus berada di group yang sama",
            status_code=400,
        )

    if moving_id is None:
        return

    # Walk up from the proposed parent: meeting the node being moved means
    # the move would close a loop and make the tree infinite.
    seen: set[uuid.UUID] = set()
    cursor: uuid.UUID | None = parent.parent_id
    while cursor is not None:
        if cursor == moving_id:
            raise AppException(
                code="VALIDATION_ERROR",
                message="Perpindahan ini membuat hierarki melingkar",
                status_code=400,
            )
        if cursor in seen:
            break
        seen.add(cursor)
        ancestor = (
            await db.execute(select(Category).where(Category.id == cursor))
        ).scalar_one_or_none()
        cursor = ancestor.parent_id if ancestor else None


async def create_category(
    db: AsyncSession, payload: CreateCategoryRequest
) -> Category:
    await get_group(db, payload.group_id)

    code = _slugify(payload.code or payload.name, CODE_MAX_LENGTH)
    if not code:
        raise AppException(
            code="VALIDATION_ERROR", message="Code tidak boleh kosong", status_code=400
        )

    clash = (
        await db.execute(
            select(Category).where(
                Category.group_id == payload.group_id, Category.code == code
            )
        )
    ).scalar_one_or_none()
    if clash is not None:
        raise AppException(
            code="CONFLICT",
            message=f"Code '{code}' sudah dipakai di group ini",
            status_code=409,
        )

    await _assert_parent_is_valid(db, payload.group_id, payload.parent_id)

    row = Category(
        id=uuid.uuid4(),
        group_id=payload.group_id,
        parent_id=payload.parent_id,
        code=code,
        name=payload.name,
        description=payload.description,
        icon=payload.icon,
        color=payload.color,
        order_index=payload.order_index,
        is_system=False,
        status="active",
    )
    db.add(row)
    await _commit_or_conflict(
        db,
        duplicate=f"Code '{code}' sudah dipakai di group ini",
        missing="Group atau induk yang dipilih sudah dihapus; muat ulang lalu coba lagi",
    )
    await db.refresh(row)
    return row


async def update_category(
    db: AsyncSession, category_id: uuid.UUID, payload: UpdateCategoryRequest
) -> Category:
    """`code` is deliberately absent: it is the reference key."""
    row = await get_category(db, category_id)

    # A null parent is a real instruction ("move to the root"), so it is told
    # apart from an omitted field rather than skipped like the others.
    if "parent_id" in payload.model_fields_set:
        if payload.parent_id is not None:
            await _assert_parent_is_valid(
                db, row.group_id, payload.parent_id, moving_id=row.id
            )
        row.parent_id = payload.parent_id

    if payload.name is not None:
        row.name = payload.name
    if payload.order_index is not None:
        row.order_index = payload.order_index
    _apply_clearable(row, payload, ("description", "icon", "color"))

    # A parent validated above can still be deleted before this lands.
    await _commit_or_conflict(
        db,
        duplicate="Code sudah dipakai di group ini",
        missing="Induk yang dipilih sudah dihapus; muat ulang lalu coba lagi",
    )
    await db.refresh(row)
    return row


async def delete_category(db: AsyncSession, category_id: uuid.UUID) -> None:
    """Deleting is the exception; deprecating is the normal path.

    Rows referenced by other tables are refused by the database itself
    (ON DELETE RESTRICT), which is why no application-level scan is needed.
    """
    row = await get_category(db, category_id)

    if row.is_system:
        raise AppException(
            code="FORBIDDEN",
            message="Kategori bawaan sistem tidak bisa dihapus, hanya di-deprecate",
            status_code=403,
        )

    # Captured now: after a failed delete the instance is expired, and
    # touching it would trigger a lazy load outside the async context.
    label = row.name

    children = (
        await db.execute(
            select(func.count(Category.id)).where(Category.parent_id == category_id)
        )
    ).scalar_one()
    if children:
        raise AppException(
            code="CONFLICT",
            message=f"Kategori ini memiliki {children} turunan",
            status_code=409,
        )

    try:
        await db.delete(row)
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        # Another table still points at this row. The database caught it;
        # turn that into an answer rather than a 500.
        await db.rollback()
        # The rollback expired every instance; reload this one explicitly so
        # the caller is not handed an object that refreshes itself lazily.
        await db.refresh(row)
        raise AppException(
            code="CONFLICT",
            message=(
                f"Kategori '{label}' masih dirujuk data lain sehingga tidak "
                "bisa dihapus. Gunakan deprecate agar rujukan yang ada "
                "tetap utuh."
            ),
            status_code=409,
        ) from exc


async def deprecate_category(
    db: AsyncSession, category_id: uuid.UUID, reason: str
) -> Category:
    row = await get_category(db, category_id)

    if not (reason or "").strip():
        raise AppException(
            code="VALIDATION_ERROR",
            message="Alasan deprecasi wajib diisi",
            status_code=400,
        )

    row.status = "deprecated"
    row.deprecated_reason = reason.strip()
    await db.commit()
    await db.refresh(row)
    return row


async def restore_category(db: AsyncSession, category_id: uuid.UUID) -> Category:
    row = await get_category(db, category_id)

    # An active item under a deprecated ancestor would still be hidden from
    # every picker, so the restore would look done while changing nothing.
    by_id = await _rows_by_id(db, row.group_id)
    blocker = _first_deprecated_ancestor(row, by_id)
    if blocker is not None:
        raise AppException(
            code="CONFLICT",
            message=(
                f"Induk '{blocker.name}' masih deprecated; "
                "pulihkan induknya lebih dulu"
            ),
            status_code=409,
        )

    row.status = "active"
    row.deprecated_reason = None
    await db.commit()
    await db.refresh(row)
    return row


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


async def get_group_tree(db: AsyncSession, group_id: uuid.UUID) -> list[Category]:
    """Every item in the group, deprecated ones included.

    This feeds the management screen, where hiding deprecated rows would
    leave the admin unable to restore them.
    """
    await get_group(db, group_id)
    return list(
        (
            await db.execute(
                select(Category)
                .where(Category.group_id == group_id)
                .order_by(Category.order_index, Category.name)
            )
        ).scalars().all()
    )


async def list_by_group_code(db: AsyncSession, code: str) -> list[Category]:
    """What other features call. Deprecated items are excluded on purpose:
    a value that should no longer be chosen must not appear in a picker.

    An inactive group yields an empty list rather than a 404: a 404 would break
    the form of the feature using it, an empty picker just offers nothing. An
    unknown code still raises 404, so a typo in a feature stays visible.
    """
    group = await get_group_by_code(db, code)
    if not group.is_active:
        return []
    # Deprecating a parent hides its whole subtree. This is decided here, at
    # read time, rather than by writing "deprecated" onto every descendant:
    # restoring the parent then brings back exactly what it hid, and a child
    # deprecated for its own reason keeps that reason.
    by_id = await _rows_by_id(db, group.id)
    visible = [
        row
        for row in by_id.values()
        if row.status == "active" and _first_deprecated_ancestor(row, by_id) is None
    ]
    return sorted(visible, key=lambda c: (c.order_index, c.name))


async def _rows_by_id(db: AsyncSession, group_id: uuid.UUID) -> dict:
    """Every item of one group in one query; parents are always in the same group."""
    rows = (
        await db.execute(select(Category).where(Category.group_id == group_id))
    ).scalars().all()
    return {row.id: row for row in rows}


def _first_deprecated_ancestor(row: Category, by_id: dict) -> Category | None:
    seen = {row.id}
    parent_id = row.parent_id
    while parent_id is not None and parent_id not in seen:
        parent = by_id.get(parent_id)
        if parent is None:
            return None
        if parent.status != "active":
            return parent
        seen.add(parent_id)
        parent_id = parent.parent_id
    return None
