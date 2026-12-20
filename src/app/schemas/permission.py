"""Permission schemas."""
import uuid

from pydantic import BaseModel

from app.schemas.common import UTCDateTime


class PermissionResponse(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    module: str
    action: str
    # Metadata that makes the permission matrix readable rather than a wall
    # of slugs: a plain sentence, the section it belongs to, and whether
    # ticking it is destructive.
    description: str | None = None
    group: str | None = None
    is_dangerous: bool = False
    created_at: UTCDateTime

    model_config = {"from_attributes": True}
