"""Profil anak, Tahap 1 (desain v6, papan 3.8 / 3.8b) — family schemas."""
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import UTCDateTime
from app.schemas.registration import full_name, normalize_phone

ConsentKind = Literal["media", "internal", "external_race", "ai"]
UpdatedByRole = Literal["parent", "admin"] | None


def _clean(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


# ── Sections (input) ────────────────────────────────────────────────────────

class GeneralIn(BaseModel):
    nickname: str | None = Field(default=None, max_length=30)
    birth_place: str | None = Field(default=None, max_length=60)
    address: str | None = Field(default=None, max_length=200)
    dominant_hand: Literal["right", "left", "both"] | None = None

    @field_validator("nickname", "birth_place", "address", mode="before")
    @classmethod
    def _trim(cls, v: str | None) -> str | None:
        return _clean(v)


class SchoolIn(BaseModel):
    school_name: str | None = Field(default=None, max_length=100)
    school_grade: str | None = Field(default=None, max_length=30)
    school_pickup: str | None = Field(default=None, max_length=60)
    school_note: str | None = Field(default=None, max_length=300)

    @field_validator("school_name", "school_grade", "school_pickup", "school_note", mode="before")
    @classmethod
    def _trim(cls, v: str | None) -> str | None:
        return _clean(v)


class HealthIn(BaseModel):
    blood_type: Literal["A", "B", "AB", "O"] | None = None
    medication_carried: str | None = Field(default=None, max_length=200)
    routine_medication: str | None = Field(default=None, max_length=200)
    doctor: str | None = Field(default=None, max_length=150)
    insurance: str | None = Field(default=None, max_length=100)
    coach_message: str | None = Field(default=None, max_length=500)
    allergy: str | None = Field(default=None, max_length=1000)
    health_condition: str | None = Field(default=None, max_length=1000)

    @field_validator(
        "medication_carried", "routine_medication", "doctor", "insurance", "coach_message",
        "allergy", "health_condition", mode="before",
    )
    @classmethod
    def _trim(cls, v: str | None) -> str | None:
        return _clean(v)


class GearIn(BaseModel):
    shoe: str | None = Field(default=None, max_length=100)
    helmet: str | None = Field(default=None, max_length=60)
    protector: str | None = Field(default=None, max_length=100)
    jersey: str | None = Field(default=None, max_length=30)

    @field_validator("shoe", "helmet", "protector", "jersey", mode="before")
    @classmethod
    def _trim(cls, v: str | None) -> str | None:
        return _clean(v)


#: section -> request model, used by the router/service to validate a raw body.
SECTION_SCHEMAS: dict[str, type[BaseModel]] = {
    "general": GeneralIn, "school": SchoolIn, "health": HealthIn, "gear": GearIn,
}


# ── Sections (output) ───────────────────────────────────────────────────────

class GeneralOut(GeneralIn):
    updated_at: UTCDateTime | None
    updated_by_role: UpdatedByRole


class SchoolOut(SchoolIn):
    updated_at: UTCDateTime | None
    updated_by_role: UpdatedByRole


class HealthOut(HealthIn):
    height_cm: float | None = None
    weight_kg: float | None = None
    updated_at: UTCDateTime | None
    updated_by_role: UpdatedByRole


class GearOut(GearIn):
    registration_gear: str
    updated_at: UTCDateTime | None
    updated_by_role: UpdatedByRole


# ── Contacts ─────────────────────────────────────────────────────────────────

class ContactIn(BaseModel):
    name: str = Field(max_length=100)
    relation: str = Field(max_length=30)
    phone: str
    can_pickup: bool = False
    emergency_order: Literal[1, 2] | None = None
    note: str | None = Field(default=None, max_length=200)

    @field_validator("name", "relation", mode="before")
    @classmethod
    def _required(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("Wajib diisi.")
        return v

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)

    @field_validator("note", mode="before")
    @classmethod
    def _trim_note(cls, v: str | None) -> str | None:
        return _clean(v)


class ContactOut(BaseModel):
    id: uuid.UUID
    name: str
    relation: str
    phone: str
    can_pickup: bool
    emergency_order: int | None
    note: str | None
    created_at: UTCDateTime
    updated_at: UTCDateTime


# ── Injuries ─────────────────────────────────────────────────────────────────

class InjuryIn(BaseModel):
    occurred_on: date
    what: str = Field(max_length=150)
    care: str | None = Field(default=None, max_length=500)

    @field_validator("what", mode="before")
    @classmethod
    def _required(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("Isi cedera & bagian tubuh.")
        return v

    @field_validator("care", mode="before")
    @classmethod
    def _trim(cls, v: str | None) -> str | None:
        return _clean(v)


class InjuryOut(BaseModel):
    id: uuid.UUID
    occurred_on: date
    what: str
    care: str | None
    source: str
    status: str
    created_at: UTCDateTime


# ── Consents ─────────────────────────────────────────────────────────────────

class ConsentIn(BaseModel):
    kind: ConsentKind
    granted: bool


class ConsentItem(BaseModel):
    granted: bool
    updated_at: UTCDateTime | None


class ConsentsOut(BaseModel):
    media: ConsentItem
    internal: ConsentItem
    external_race: ConsentItem
    ai: ConsentItem


# ── Documents & gallery (Profil anak Tahap 3 — Dokumen & Galeri foto) ──────

DocumentStatus = Literal["missing", "uploaded", "expiring", "expired"]


class DocumentFileOut(BaseModel):
    id: uuid.UUID
    content_type: str
    uploaded_at: UTCDateTime
    valid_until: date | None
    is_pdf: bool


class DocumentOut(BaseModel):
    key: str
    label: str
    required: bool
    status: DocumentStatus
    file: DocumentFileOut | None


class PhotoOut(BaseModel):
    id: uuid.UUID
    uploaded_at: UTCDateTime
    is_cover: bool
    width: int | None
    height: int | None


class AthleteCoverOut(BaseModel):
    id: uuid.UUID


# ── Athlete header / list / detail ──────────────────────────────────────────

class ProgramRef(BaseModel):
    id: uuid.UUID
    name: str


class AthleteSummaryOut(BaseModel):
    id: uuid.UUID
    is_self: bool
    name: str
    first_name: str
    initials: str
    reg_no: str | None
    status: str
    program: ProgramRef
    level: None = None
    coach: None = None
    submitted_at: UTCDateTime | None
    age: int
    cover_photo_id: uuid.UUID | None = None


class AccountHolderOut(BaseModel):
    name: str
    relation: str | None
    phone: str
    email: str
    is_emergency_contact: bool


class AthleteDetailOut(AthleteSummaryOut):
    sex: str
    birth_date: date
    general: GeneralOut
    school: SchoolOut | None
    health: HealthOut
    gear: GearOut
    account_holder: AccountHolderOut
    contacts: list[ContactOut]
    injuries: list[InjuryOut]
    consents: ConsentsOut
    documents: list[DocumentOut]
    cover: AthleteCoverOut | None = None
    photo_count: int = 0


# ── Keluarga & akses, Tahap 2 (desain v6, papan 3.8/3.8b, 2.3) ──────────────

RelationLit = Literal["Ayah", "Ibu"]


class FamilyMemberOut(BaseModel):
    user_id: uuid.UUID
    name: str
    relation: RelationLit | None
    email: str
    phone: str
    is_owner: bool
    is_me: bool


class FamilyInvitationOut(BaseModel):
    id: uuid.UUID
    email: str
    relation: RelationLit
    status: Literal["pending"]
    expires_at: UTCDateTime
    invited_by_name: str


class FamilyMembersOut(BaseModel):
    members: list[FamilyMemberOut]
    invitation: FamilyInvitationOut | None
    can_invite: bool
    invite_relation: RelationLit | None
    needs_relation: bool


class InvitationCreateIn(BaseModel):
    email: str

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v: str) -> str:
        return (v or "").strip().lower()


class InvitationCreateOut(FamilyInvitationOut):
    email_sent: bool


class InvitationChildBrief(BaseModel):
    first_name: str
    initials: str
    meta: str


class InvitationLookupOut(BaseModel):
    status: Literal["valid", "used", "invalid"]
    inviter_name: str | None = None
    inviter_relation: RelationLit | None = None
    relation: RelationLit | None = None
    email: str | None = None
    children: list[InvitationChildBrief] = []


class AcceptNewIn(BaseModel):
    """Buat akun lewat undangan (contract §API accept/new)."""

    token: str
    name: str
    phone: str
    password: str
    terms: Literal[True]

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return full_name(v)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)

    @field_validator("password")
    @classmethod
    def _password(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password minimal 8 karakter")
        if not any(c.isupper() for c in v):
            raise ValueError("Password harus mengandung huruf besar")
        if not any(c.islower() for c in v):
            raise ValueError("Password harus mengandung huruf kecil")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password harus mengandung angka")
        if not any(c in "!@#$%^&*()_+-=[]{}|;':\",./<>?" for c in v):
            raise ValueError("Password harus mengandung simbol")
        return v


class AcceptLoginIn(BaseModel):
    """Masuk dengan akun yang sudah ada lalu tertaut (contract §API accept/login)."""

    token: str
    email: str
    password: str
