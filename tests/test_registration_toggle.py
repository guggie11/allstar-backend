"""Pendaftaran mandiri (POST /auth/register) hanya terbuka bila ALLOW_REGISTRATION aktif."""
from sqlalchemy import func, select

from app.core.config import Settings, settings
from app.models.user import User


def _payload(email: str) -> dict:
    return {"name": "Tamu", "email": email, "password": "P@ssw0rd!123"}


async def test_register_rejected_when_disabled(async_client, test_db, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_REGISTRATION", False)
    resp = await async_client.post("/api/v1/auth/register", json=_payload("tamu-ditolak@example.com"))
    assert resp.status_code == 403
    count = await test_db.scalar(
        select(func.count()).select_from(User).where(User.email == "tamu-ditolak@example.com")
    )
    assert count == 0


async def test_register_allowed_when_enabled(async_client, test_db, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_REGISTRATION", True)
    resp = await async_client.post("/api/v1/auth/register", json=_payload("tamu-diterima@example.com"))
    assert resp.status_code == 200


def test_registration_defaults_off():
    """Aman secara default: instalasi yang lupa mengatur env tidak membuka pendaftaran."""
    assert Settings.model_fields["ALLOW_REGISTRATION"].default is False
