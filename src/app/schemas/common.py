"""Common response schemas."""
from datetime import UTC, datetime
from typing import Annotated, Generic, TypeVar

from pydantic import BaseModel, PlainSerializer


def _utc_iso(value: datetime) -> str:
    """The database keeps naive UTC; say so on the wire.

    Without a zone, browsers read "2026-12-20T06:42:42" as local time and show
    it 7 hours early in WIB. Aware values are converted to UTC first.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


UTCDateTime = Annotated[datetime, PlainSerializer(_utc_iso, return_type=str, when_used="json")]
"""A point in time in an API response, sent as ISO 8601 UTC ending in "Z"."""

T = TypeVar("T")


class SuccessResponse(BaseModel, Generic[T]):
    data: T | None = None
    message: str = "OK"


class ErrorDetail(BaseModel):
    field: str | None = None
    message: str


class ErrorBody(BaseModel):
    code: str
    message: str
    details: list[ErrorDetail] = []
    request_id: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


class PaginatedResponse(BaseModel, Generic[T]):
    data: list[T]
    total: int
    page: int
    per_page: int
    message: str = "OK"
