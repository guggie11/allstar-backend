"""Auth request/response schemas."""
import uuid

from pydantic import BaseModel, EmailStr, field_validator

from app.schemas.common import UTCDateTime


class RegisterRequest(BaseModel):
    name: str
    email: EmailStr
    password: str

    @field_validator("password")
    @classmethod
    def validate_password_policy(cls, v: str) -> str:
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


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    password: str

    @field_validator("password")
    @classmethod
    def validate_password_policy(cls, v: str) -> str:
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


class ResendVerificationRequest(BaseModel):
    email: EmailStr


class AcceptInvitationRequest(BaseModel):
    token: str
    password: str

    @field_validator("password")
    @classmethod
    def validate_password_policy(cls, v: str) -> str:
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


class RoleBrief(BaseModel):
    """Just enough role identity for the UI to reason about."""

    id: uuid.UUID
    name: str
    slug: str

    model_config = {"from_attributes": True}


class UserResponse(BaseModel):
    id: uuid.UUID
    name: str
    email: str
    status: str
    avatar: str | None = None
    is_verified: bool
    last_login_at: UTCDateTime | None = None
    created_at: UTCDateTime
    roles: list[RoleBrief] = []
    # Flat, de-duplicated slugs ("users.read"). The UI does a plain lookup;
    # without this it cannot evaluate permissions at all.
    permissions: list[str] = []

    model_config = {"from_attributes": True}


class UserBriefResponse(BaseModel):
    id: uuid.UUID
    name: str
    email: str
    status: str

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserBriefResponse


class UserInvitationLookupOut(BaseModel):
    """GET /auth/invitations/lookup — only what /accept-invitation needs to

    show the invited email before the user sets a password (polesan-undangan
    §3). Never includes the token or anything about which account it is.
    """

    email: str
    name: str
    expires_at: UTCDateTime
