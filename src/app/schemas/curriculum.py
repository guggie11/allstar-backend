"""Curriculum schemas.

Update has no `code`: it is the stable key, and the service refuses a
change even if one is forced in.
"""
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Measurement = Literal["rubric", "rubric_time", "rubric_count", "numeric", "scale", "none"]
HEX_COLOR = r"^#[0-9a-fA-F]{6}$"


class CurriculumCategoryResponse(BaseModel):
    id: uuid.UUID
    parent_id: uuid.UUID | None = None
    code: str
    name: str
    description: str | None = None
    color: str | None = None
    icon: str | None = None
    default_measurement: str
    default_required: bool
    order_index: int
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class CurriculumCategoryNode(CurriculumCategoryResponse):
    children: list[CurriculumCategoryResponse] = []


class CreateCurriculumCategoryRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    parent_id: uuid.UUID | None = None
    description: str | None = Field(default=None, max_length=300)
    # Omitted on a subcategory = copied from its category.
    color: str | None = Field(default=None, pattern=HEX_COLOR)
    icon: str | None = Field(default=None, max_length=50)
    default_measurement: Measurement | None = None
    default_required: bool | None = None
    order_index: int | None = Field(default=None, ge=0)


class UpdateCurriculumCategoryRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    parent_id: uuid.UUID | None = None
    description: str | None = Field(default=None, max_length=300)
    color: str | None = Field(default=None, pattern=HEX_COLOR)
    icon: str | None = Field(default=None, max_length=50)
    default_measurement: Measurement | None = None
    default_required: bool | None = None
    order_index: int | None = Field(default=None, ge=0)
    is_active: bool | None = None
