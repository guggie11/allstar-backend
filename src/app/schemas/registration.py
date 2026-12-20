"""Self-service registration schemas (design v4 board 09)."""
import re
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.schemas.auth import RegisterRequest
from app.schemas.common import UTCDateTime

_PHONE = re.compile(r"^08\d{8,11}$")


def normalize_phone(value: str) -> str:
    """'+62 812-3456-7890' -> '081234567890'. Raises ValueError when it is not a mobile number."""
    digits = re.sub(r"\D", "", value or "")
    if digits.startswith("62"):
        digits = "0" + digits[2:]
    if not _PHONE.match(digits):
        raise ValueError("Nomor handphone diawali 08, 10–13 angka.")
    return digits


def full_name(value: str) -> str:
    value = " ".join((value or "").split())
    if len(value) < 3 or len(value) > 100:
        raise ValueError("Isi nama lengkap.")
    return value


def _clean(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


class AccountCreate(RegisterRequest):
    """Step 1, Akun. The password rules are the app's own (RegisterRequest)."""

    kind: Literal["parent", "self"]
    phone: str
    relation: Literal["Ayah", "Ibu", "Wali"] | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return full_name(v)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)

    @model_validator(mode="after")
    def _relation(self) -> "AccountCreate":
        if self.kind == "parent" and self.relation is None:
            raise ValueError("Pilih hubungan dengan anak.")
        if self.kind == "self":
            self.relation = None
        return self


class GoogleAccountCreate(BaseModel):
    """Step 1 with Google: name and email came from Google, no password."""

    kind: Literal["parent", "self"]
    name: str
    phone: str
    relation: Literal["Ayah", "Ibu", "Wali"] | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return full_name(v)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)

    @model_validator(mode="after")
    def _relation(self) -> "GoogleAccountCreate":
        if self.kind == "parent" and self.relation is None:
            raise ValueError("Pilih hubungan dengan anak.")
        if self.kind == "self":
            self.relation = None
        return self


class GoogleSignupOut(BaseModel):
    email: EmailStr
    name: str


class AccountUpdate(BaseModel):
    name: str | None = None
    phone: str | None = None
    relation: Literal["Ayah", "Ibu", "Wali"] | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return None if v is None else full_name(v)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str | None) -> str | None:
        return None if v is None else normalize_phone(v)


class AthleteIn(BaseModel):
    """Step 2, Data anak (or Data diri). Saved whole; the form checks it before saving."""

    name: str
    birth_date: date
    sex: Literal["L", "P"]
    experience: Literal["none", "self_taught", "club"]
    previous_club: str | None = Field(default=None, max_length=100)
    gear: Literal["complete", "skates_only", "advice"]
    health_condition: str | None = Field(default=None, max_length=1000)
    allergy: str | None = Field(default=None, max_length=1000)
    injury: str | None = Field(default=None, max_length=1000)
    emergency_same_as_account: bool = True
    emergency_name: str | None = Field(default=None, max_length=100)
    emergency_phone: str | None = None
    program_id: uuid.UUID

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return full_name(v)

    @field_validator("previous_club", "health_condition", "allergy", "injury", "emergency_name")
    @classmethod
    def _optional(cls, v: str | None) -> str | None:
        return _clean(v)

    @field_validator("emergency_phone")
    @classmethod
    def _ec_phone(cls, v: str | None) -> str | None:
        v = _clean(v)
        return None if v is None else normalize_phone(v)

    @model_validator(mode="after")
    def _rules(self) -> "AthleteIn":
        if self.experience == "club" and not self.previous_club:
            raise ValueError("Sebutkan nama klub sebelumnya.")
        if self.experience != "club":
            self.previous_club = None
        if self.emergency_same_as_account:
            self.emergency_name = None
            self.emergency_phone = None
        elif not self.emergency_name or len(self.emergency_name) < 3 or not self.emergency_phone:
            raise ValueError("Isi nama dan nomor kontak darurat.")
        return self


class SubmitIn(BaseModel):
    """Step 3 and 4: the consents, given once for every athlete being sent."""

    rules: bool
    risk: bool
    data: bool
    media: bool = False


class ProgramOption(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    schedule: str


class AthleteOut(BaseModel):
    id: uuid.UUID
    is_self: bool
    name: str
    birth_date: date
    age: int
    age_category: str
    sex: str
    experience: str
    previous_club: str | None
    gear: str
    health_condition: str | None
    allergy: str | None
    injury: str | None
    emergency_same_as_account: bool
    emergency_name: str | None
    emergency_phone: str | None
    program_id: uuid.UUID
    program_name: str
    status: str
    reg_no: str | None
    submitted_at: UTCDateTime | None
    media_consent: bool


class RegistrationOut(BaseModel):
    kind: str
    name: str
    email: EmailStr
    phone: str
    relation: str | None
    email_verified: bool
    athletes: list[AthleteOut]
