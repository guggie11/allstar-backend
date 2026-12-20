"""Notification schemas."""
import uuid

from pydantic import BaseModel

from app.schemas.common import UTCDateTime


class NotificationResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    title: str
    message: str | None
    type: str
    is_read: bool
    link: str | None
    created_at: UTCDateTime

    model_config = {"from_attributes": True}


class UnreadCountResponse(BaseModel):
    count: int


class MarkReadResponse(BaseModel):
    updated: int
