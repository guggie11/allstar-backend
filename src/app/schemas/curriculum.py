"""Curriculum schemas.

Update has no `code`: it is the stable key, and the service refuses a
change even if one is forced in.
"""
import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import UTCDateTime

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
    created_at: UTCDateTime
    updated_at: UTCDateTime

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


# ── Materials (design v3 board 07/08) ──────────────────────────────────────

Risk = Literal["low", "medium", "high"]
Modality = Literal["skates", "no_skates"]


class Mistake(BaseModel):
    mistake: str = Field(min_length=1, max_length=200)
    cue: str = Field(min_length=1, max_length=200)


class MaterialResponse(BaseModel):
    id: uuid.UUID
    subcategory_id: uuid.UUID
    name: str
    tier_id: uuid.UUID
    measurement: str | None = None
    required: bool
    objective: str | None = None
    steps: list[str] = []
    mistakes: list[Mistake] = []
    rubric: list[str] = []
    risk: str
    protective_gear: str | None = None
    equipment: str | None = None
    dose: str | None = None
    video_url: str | None = None
    code: str | None = None
    modality: str | None = None
    age_group: str | None = None
    safety_notes: str | None = None
    sources: str | None = None
    video_note: str | None = None
    prerequisite_note: str | None = None
    unlock_note: str | None = None
    order_index: int
    is_active: bool
    discipline_ids: list[uuid.UUID] = []
    prerequisite_ids: list[uuid.UUID] = []
    created_at: UTCDateTime
    updated_at: UTCDateTime

    model_config = {"from_attributes": True}


class _MaterialFields(BaseModel):
    measurement: Measurement | None = None
    objective: str | None = Field(default=None, max_length=2000)
    steps: list[str] | None = Field(default=None, max_length=20)
    mistakes: list[Mistake] | None = Field(default=None, max_length=20)
    #: Four levels (Belum bisa, Dalam proses, Cukup baik, Mahir), or none yet.
    rubric: list[str] | None = Field(default=None, max_length=4)
    risk: Risk | None = None
    protective_gear: str | None = Field(default=None, max_length=200)
    equipment: str | None = Field(default=None, max_length=200)
    dose: str | None = Field(default=None, max_length=100)
    video_url: str | None = Field(default=None, max_length=500, pattern=r"^https?://\S+$")
    code: str | None = Field(default=None, min_length=1, max_length=20)
    modality: Modality | None = None
    age_group: str | None = Field(default=None, max_length=20)
    safety_notes: str | None = Field(default=None, max_length=2000)
    sources: str | None = Field(default=None, max_length=200)
    video_note: str | None = Field(default=None, max_length=300)
    prerequisite_note: str | None = Field(default=None, max_length=300)
    unlock_note: str | None = Field(default=None, max_length=300)
    discipline_ids: list[uuid.UUID] | None = Field(default=None, max_length=20)
    prerequisite_ids: list[uuid.UUID] | None = Field(default=None, max_length=20)
    order_index: int | None = Field(default=None, ge=0)
    is_active: bool | None = None


    @field_validator("rubric")
    @classmethod
    def _four_or_none(cls, value):
        if value is not None and len(value) not in (0, 4):
            raise ValueError("Rubrik berisi empat tingkat, atau kosong")
        return value


class CreateMaterialRequest(_MaterialFields):
    subcategory_id: uuid.UUID
    name: str = Field(min_length=1, max_length=150)
    tier_id: uuid.UUID
    #: Omitted = the subcategory's default.
    required: bool | None = None


class UpdateMaterialRequest(_MaterialFields):
    subcategory_id: uuid.UUID | None = None
    name: str | None = Field(default=None, min_length=1, max_length=150)
    tier_id: uuid.UUID | None = None
    required: bool | None = None


class ReferenceResponse(BaseModel):
    id: uuid.UUID
    code: str
    author: str | None = None
    title: str
    year: str | None = None
    used_for: str | None = None
    url: str | None = None

    model_config = {"from_attributes": True}
