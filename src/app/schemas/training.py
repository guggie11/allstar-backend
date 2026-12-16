"""Training reference data schemas (F-31)."""
import uuid
from datetime import datetime, time
from typing import Literal

from pydantic import BaseModel, Field, model_validator

HEX_COLOR = r"^#[0-9a-fA-F]{6}$"
ProgramKind = Literal["regular", "private", "seasonal", "event"]


# ── Shared ─────────────────────────────────────────────────────────────────


class ReferenceResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    order_index: int
    is_active: bool
    #: How many rows point at this one; >0 means it can only be switched off.
    used: int = 0
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class _Write(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=300)
    order_index: int | None = Field(default=None, ge=0)
    is_active: bool | None = None


class _Create(_Write):
    name: str = Field(min_length=1, max_length=100)


# ── Disciplines and tiers (name + colour) ──────────────────────────────────


class ColoredResponse(ReferenceResponse):
    color: str | None = None


class ColoredCreate(_Create):
    color: str | None = Field(default=None, pattern=HEX_COLOR)


class ColoredUpdate(_Write):
    color: str | None = Field(default=None, pattern=HEX_COLOR)


# ── Venues ─────────────────────────────────────────────────────────────────


class VenueResponse(ReferenceResponse):
    address: str | None = None


class VenueCreate(_Create):
    address: str | None = Field(default=None, max_length=300)


class VenueUpdate(_Write):
    address: str | None = Field(default=None, max_length=300)


# ── Class levels ───────────────────────────────────────────────────────────


class CoachRef(BaseModel):
    id: uuid.UUID
    name: str

    model_config = {"from_attributes": True}


class ClassLevelResponse(ReferenceResponse):
    tier_id: uuid.UUID
    capacity: int | None = None
    head_coach: CoachRef | None = None
    discipline_ids: list[uuid.UUID] = []
    promo_attendance_pct: int = 80
    promo_material_pct: int = 100
    promo_min_months: int = 4
    promo_exam: bool = True


class _Promotion(BaseModel):
    """Move-up requirements; omitted = untouched (or the default on create)."""

    promo_attendance_pct: int | None = Field(default=None, ge=0, le=100)
    promo_material_pct: int | None = Field(default=None, ge=0, le=100)
    promo_min_months: int | None = Field(default=None, ge=0, le=60)
    promo_exam: bool | None = None


class ClassLevelCreate(_Create, _Promotion):
    tier_id: uuid.UUID
    capacity: int | None = Field(default=None, ge=1, le=500)
    head_coach_id: uuid.UUID | None = None
    discipline_ids: list[uuid.UUID] = []


class ClassLevelUpdate(_Write, _Promotion):
    tier_id: uuid.UUID | None = None
    capacity: int | None = Field(default=None, ge=1, le=500)
    head_coach_id: uuid.UUID | None = None
    discipline_ids: list[uuid.UUID] | None = None


# ── Programs ───────────────────────────────────────────────────────────────


class SlotIn(BaseModel):
    weekday: int = Field(ge=0, le=6)
    start_time: time
    end_time: time
    venue_id: uuid.UUID | None = None
    class_level_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _ends_after_start(self):
        if self.end_time <= self.start_time:
            raise ValueError("Jam selesai harus setelah jam mulai")
        return self


class SlotResponse(SlotIn):
    id: uuid.UUID

    model_config = {"from_attributes": True}


class ProgramResponse(ReferenceResponse):
    kind: str
    #: Classes that may join, in ladder order.
    level_ids: list[uuid.UUID] = []
    slots: list[SlotResponse] = []


class ProgramCreate(_Create):
    kind: ProgramKind = "regular"
    level_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    slots: list[SlotIn] = Field(default_factory=list, max_length=30)


class ProgramUpdate(_Write):
    kind: ProgramKind | None = None
    #: Omitted = untouched; a list replaces the set.
    level_ids: list[uuid.UUID] | None = Field(default=None, max_length=100)
    #: Omitted = untouched; a list replaces every slot.
    slots: list[SlotIn] | None = Field(default=None, max_length=30)
