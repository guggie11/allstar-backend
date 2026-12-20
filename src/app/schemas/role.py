"""Role schemas."""
import uuid

from pydantic import BaseModel, Field

from app.schemas.common import UTCDateTime
from app.schemas.permission import PermissionResponse


class RoleResponse(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    description: str | None = None
    is_system: bool
    is_active: bool
    # platform / built-in / custom — drives the badge and the edit lock.
    kind: str = "custom"
    # How many users hold this role; shown next to the badge.
    user_count: int = 0
    created_at: UTCDateTime
    updated_at: UTCDateTime

    model_config = {"from_attributes": True}


class RoleWithPermissionsResponse(RoleResponse):
    permissions: list[PermissionResponse] = []


class CreateRoleRequest(BaseModel):
    # Bounded by roles.name (String(100)). The slug is bounded separately in
    # the service: lowercasing can make it longer than the name.
    name: str = Field(min_length=1, max_length=100)
    description: str | None = None


class UpdateRoleRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = None
    is_active: bool | None = None


class AssignPermissionsRequest(BaseModel):
    permission_ids: list[uuid.UUID]
