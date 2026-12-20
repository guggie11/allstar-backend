"""Audit log schemas."""
import uuid

from pydantic import BaseModel

from app.schemas.common import UTCDateTime


class AuditLogResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID | None = None
    user_name: str | None = None
    action: str
    module: str
    entity_id: str | None = None
    ip_address: str | None = None
    request_id: str | None = None
    created_at: UTCDateTime

    model_config = {"from_attributes": True}
