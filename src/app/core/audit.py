"""Audit log helper: log_action()."""
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog

# Fields that must never appear in audit logs
_SENSITIVE_FIELDS = {"password", "password_hash", "token", "secret"}


def _sanitize(value: Any) -> Any:
    """Recursively remove sensitive keys from a dict."""
    if isinstance(value, dict):
        return {k: _sanitize(v) for k, v in value.items() if k not in _SENSITIVE_FIELDS}
    if isinstance(value, list):
        return [_sanitize(v) for v in value]
    return value


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def log_action(
    db: AsyncSession,
    user_id: uuid.UUID | str | None,
    action: str,
    module: str,
    entity_id: str | None = None,
    old_value: Any | None = None,
    new_value: Any | None = None,
    request: Request | None = None,
) -> None:
    """Persist an audit log entry.

    Sensitive fields (password, password_hash, token, secret) are stripped
    from old_value / new_value before storing.
    """
    ip_address: str | None = None
    user_agent: str | None = None
    request_id: str | None = None

    if request is not None:
        ip_address = request.headers.get("x-forwarded-for") or (
            request.client.host if request.client else None
        )
        user_agent = request.headers.get("user-agent")
        request_id = getattr(request.state, "request_id", None)
        if request_id is not None:
            request_id = str(request_id)

    if isinstance(user_id, str):
        try:
            user_id = uuid.UUID(user_id)
        except ValueError:
            user_id = None

    entry = AuditLog(
        id=uuid.uuid4(),
        user_id=user_id,
        action=action,
        module=module,
        entity_id=str(entity_id) if entity_id is not None else None,
        old_value=_sanitize(old_value) if old_value is not None else None,
        new_value=_sanitize(new_value) if new_value is not None else None,
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        created_at=_now(),
    )
    db.add(entry)
    # We intentionally do NOT commit here — the caller is responsible for commit.
    # This lets log_action be part of an existing transaction.
    await db.flush()


logger = logging.getLogger(__name__)


async def audit_after_commit(
    db: AsyncSession,
    *,
    action: str,
    module: str,
    refresh: tuple = (),
    **kwargs: Any,
) -> None:
    """Write and commit an audit entry for a change that is already committed.

    A failure here must not undo or hide the change, so it is not raised: a
    500 would make a client retry a create that already happened. It must not
    vanish either, which is what `contextlib.suppress` did: it is logged with
    enough to find the change. The session is rolled back so it stays usable,
    and the objects in `refresh` are reloaded because a rollback expires them.
    """
    try:
        await log_action(db, action=action, module=module, **kwargs)
        await db.commit()
    except Exception:
        logger.exception(
            "audit entry lost: action=%s module=%s entity_id=%s user_id=%s",
            action, module, kwargs.get("entity_id"), kwargs.get("user_id"),
        )
        # Recovery can fail for the same reason the audit did (a dropped
        # connection). It is reported, but never allowed to turn a committed
        # change into a 500.
        try:
            await db.rollback()
            for obj in refresh:
                await db.refresh(obj)
        except Exception:
            logger.exception(
                "session not recovered after lost audit entry: action=%s "
                "module=%s entity_id=%s",
                action, module, kwargs.get("entity_id"),
            )
