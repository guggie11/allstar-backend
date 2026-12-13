"""Login SSO tidak boleh menjadi jalan pintas pendaftaran saat ALLOW_REGISTRATION mati."""
import uuid

import pytest
from sqlalchemy import func, select

from app.api.v1.auth.oauth import get_or_create_oauth_user
from app.core.exceptions import AppException
from app.models.user import User


async def _count(db, email: str) -> int:
    return await db.scalar(select(func.count()).select_from(User).where(User.email == email))


async def test_unknown_email_rejected_when_registration_closed(test_db):
    email = "orang-asing@example.com"
    with pytest.raises(AppException) as exc:
        await get_or_create_oauth_user(
            test_db, email=email, name="Asing", provider="google", oauth_id="g-1", allow_create=False
        )
    assert exc.value.code == "REGISTRATION_DISABLED"
    assert await _count(test_db, email) == 0


async def test_existing_member_can_still_sign_in_when_registration_closed(test_db):
    email = "anggota@example.com"
    test_db.add(User(id=uuid.uuid4(), name="Anggota", email=email, status="active", is_verified=True))
    await test_db.commit()

    user = await get_or_create_oauth_user(
        test_db, email=email, name="Anggota", provider="google", oauth_id="g-2", allow_create=False
    )
    assert user.email == email
    assert user.oauth_provider == "google"
    assert await _count(test_db, email) == 1


async def test_unknown_email_created_when_registration_open(test_db):
    email = "baru@example.com"
    user = await get_or_create_oauth_user(
        test_db, email=email, name="Baru", provider="google", oauth_id="g-3", allow_create=True
    )
    assert user.email == email
    assert await _count(test_db, email) == 1
