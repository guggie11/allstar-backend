"""Audit log business logic service."""
import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.user import User

CLUB_TZ = ZoneInfo("Asia/Jakarta")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _as_naive_utc(value: datetime | None) -> datetime | None:
    """created_at is naive UTC; a filter sent with a zone (e.g. a value copied
    from a response, which now ends in "Z") is converted to the same form."""
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _wib_day_start_utc(d: date) -> datetime:
    """00:00 WIB of day `d`, as naive UTC (the column's form)."""
    local = datetime(d.year, d.month, d.day, tzinfo=CLUB_TZ)
    return local.astimezone(UTC).replace(tzinfo=None)


def _date_from_bound(value: date | datetime | None) -> datetime | None:
    """A bare `date` means "from the start of that WIB day"; a full datetime
    (optionally with a zone) is an exact instant, kept as before."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_naive_utc(value)
    return _wib_day_start_utc(value)


def _date_to_bound(value: date | datetime | None) -> tuple[datetime | None, bool]:
    """Returns (bound, exclusive). A bare `date` is inclusive of the whole WIB
    day, so the bound is the *next* WIB day's start, compared with `<`."""
    if value is None:
        return None, False
    if isinstance(value, datetime):
        return _as_naive_utc(value), False
    return _wib_day_start_utc(value + timedelta(days=1)), True


async def list_audit_logs(
    db: AsyncSession,
    user_id: uuid.UUID | None = None,
    module: str | None = None,
    action: str | None = None,
    date_from: date | datetime | None = None,
    date_to: date | datetime | None = None,
    page: int = 1,
    per_page: int = 20,
) -> tuple[list[dict], int]:
    """Return (list of row dicts with user_name, total)."""
    date_from = _date_from_bound(date_from)
    date_to, date_to_exclusive = _date_to_bound(date_to)
    base_query = select(
        AuditLog,
        User.name.label("user_name"),
    ).outerjoin(User, User.id == AuditLog.user_id)

    count_query = select(func.count()).select_from(AuditLog)

    if user_id is not None:
        base_query = base_query.where(AuditLog.user_id == user_id)
        count_query = count_query.where(AuditLog.user_id == user_id)

    if module:
        base_query = base_query.where(AuditLog.module == module)
        count_query = count_query.where(AuditLog.module == module)

    if action:
        base_query = base_query.where(AuditLog.action == action)
        count_query = count_query.where(AuditLog.action == action)

    if date_from:
        base_query = base_query.where(AuditLog.created_at >= date_from)
        count_query = count_query.where(AuditLog.created_at >= date_from)

    if date_to:
        if date_to_exclusive:
            base_query = base_query.where(AuditLog.created_at < date_to)
            count_query = count_query.where(AuditLog.created_at < date_to)
        else:
            base_query = base_query.where(AuditLog.created_at <= date_to)
            count_query = count_query.where(AuditLog.created_at <= date_to)

    total_result = await db.execute(count_query)
    total = total_result.scalar_one()

    base_query = (
        base_query
        .order_by(AuditLog.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    result = await db.execute(base_query)
    rows = result.all()

    items = []
    for row in rows:
        log: AuditLog = row[0]
        user_name: str | None = row[1]
        items.append({
            "id": log.id,
            "user_id": log.user_id,
            "user_name": user_name,
            "action": log.action,
            "module": log.module,
            "entity_id": log.entity_id,
            "ip_address": log.ip_address,
            "request_id": log.request_id,
            "created_at": log.created_at,
        })

    return items, total
