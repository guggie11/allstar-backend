"""App settings schemas."""
import uuid

from pydantic import BaseModel

from app.schemas.common import UTCDateTime


class SettingResponse(BaseModel):
    id: uuid.UUID
    key: str
    value: str | None = None
    type: str
    is_public: bool
    is_secret: bool
    updated_at: UTCDateTime
    created_at: UTCDateTime

    model_config = {"from_attributes": True}


class PublicSettingResponse(BaseModel):
    key: str
    value: str | None = None
    type: str


class UpdateSettingRequest(BaseModel):
    value: str | None = None
