"""Profil anak Tahap 3 — security follow-ups: file perms + per-user rate limit."""
import io
import stat
import uuid
from datetime import date

import pytest
from PIL import Image
from sqlalchemy import delete, select

from app.api.v1.auth.router import limiter as auth_limiter
from app.core import storage
from app.models.audit import AuditLog
from app.models.family import AthleteFile
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import Program, Venue
from app.models.user import User

API = "/api/v1/family"


@pytest.fixture(autouse=True)
async def _cleanup(test_db, tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PRIVATE_UPLOAD_DIR", str(tmp_path))
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("famsec-%@example.com"))))]
    athletes = [a for a, in (await test_db.execute(select(Athlete.id).where(Athlete.account_id.in_(users))))]
    await test_db.execute(delete(AthleteFile).where(AthleteFile.athlete_id.in_(athletes)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("FamSec prog %"))))]
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(Venue).where(Venue.name.like("FamSec venue %")))
    await test_db.commit()


async def _program(test_db) -> uuid.UUID:
    venue = Venue(id=uuid.uuid4(), name=f"FamSec venue {uuid.uuid4().hex[:6]}")
    prog = Program(id=uuid.uuid4(), name=f"FamSec prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add_all([venue, prog])
    await test_db.commit()
    return prog.id


async def _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, program_id):
    email = f"famsec-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email)
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name="Kayla Putri",
        birth_date=date(2016, 5, 2), sex="P", experience="none", gear="advice",
        program_id=program_id, status="pending", reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}", media_consent=False,
    )
    test_db.add(athlete)
    await test_db.commit()
    await test_db.refresh(athlete)
    headers = auth_headers(user)
    csrf = uuid.uuid4().hex
    async_client.cookies.set("csrf_token", csrf)
    headers["X-CSRF-Token"] = csrf
    return user, athlete, headers


def _plain_jpeg(size=(40, 20)) -> bytes:
    img = Image.new("RGB", size, (200, 40, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


async def _upload_photo(client, headers, athlete_id, content):
    return await client.post(
        f"{API}/athletes/{athlete_id}/photos", headers=headers, files={"file": ("x.jpg", content, "image/jpeg")},
    )


def _mode(path) -> str:
    return stat.S_IMODE(path.stat().st_mode)


# ── 1. Explicit permissions ─────────────────────────────────────────────────

async def test_uploaded_files_are_0600_and_dirs_are_0700(async_client, test_db, create_test_user, auth_headers, tmp_path):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())
    assert res.status_code == 201, res.text
    photo_id = uuid.UUID(res.json()["data"]["id"])

    full = storage.file_path(athlete.id, photo_id, "jpg")
    thumb = storage.thumb_path(athlete.id, photo_id)
    assert full.exists() and thumb.exists()
    assert _mode(full) == 0o600, oct(_mode(full))
    assert _mode(thumb) == 0o600, oct(_mode(thumb))

    athlete_dir = storage.athlete_dir(athlete.id)
    athletes_dir = athlete_dir.parent
    assert _mode(athlete_dir) == 0o700, oct(_mode(athlete_dir))
    assert _mode(athletes_dir) == 0o700, oct(_mode(athletes_dir))
    assert _mode(tmp_path) == 0o700, oct(_mode(tmp_path))


async def test_sabotage_world_readable_permissions_would_be_caught(tmp_path, monkeypatch):
    """Sabotage check: if _atomic_write stopped fchmod'ing 0600 (e.g. relied
    only on umask), this test — not production — is where that regresses.
    """
    from app.core.config import settings as app_settings

    monkeypatch.setattr(app_settings, "PRIVATE_UPLOAD_DIR", str(tmp_path))
    athlete_id = uuid.uuid4()
    file_id = uuid.uuid4()
    orig_fchmod = __import__("os").fchmod
    calls = []

    def _spy(fd, mode):
        calls.append(mode)
        return orig_fchmod(fd, mode)

    monkeypatch.setattr("os.fchmod", _spy)
    storage._atomic_write(storage.file_path(athlete_id, file_id, "jpg"), b"not-really-a-jpeg")
    assert calls == [0o600], "fchmod(0o600) must be called exactly once, before the file is renamed into place"


# ── 2. Rate limit per user, not per IP ──────────────────────────────────────

@pytest.fixture
def _enable_upload_limiter(monkeypatch):
    """conftest disables rate limiting globally for every other test; here we
    need it ON (at a low ceiling) to prove the per-user key actually works.
    """
    from app.core.config import settings as app_settings

    original_enabled = auth_limiter.enabled
    original_limit = app_settings.UPLOAD_RATE_LIMIT
    auth_limiter.enabled = True
    monkeypatch.setattr(app_settings, "UPLOAD_RATE_LIMIT", "2/hour")
    yield
    auth_limiter.enabled = original_enabled
    monkeypatch.setattr(app_settings, "UPLOAD_RATE_LIMIT", original_limit)
    auth_limiter.reset()


async def test_same_user_hits_429_after_the_limit(
    async_client, test_db, create_test_user, auth_headers, _enable_upload_limiter,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)

    assert (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).status_code == 201
    assert (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).status_code == 201
    res = await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())
    assert res.status_code == 429, res.text


async def test_two_linked_parents_sharing_one_athlete_url_do_not_share_the_quota(
    async_client, test_db, create_test_user, auth_headers, _enable_upload_limiter,
):
    """slowapi's default key_style is the resolved URL, so two different
    families already land in different buckets (different athlete_id in the
    path) regardless of key_func — that is not a meaningful test of
    per-user vs per-IP. The real same-URL-different-user case is two linked
    parents (Keluarga & akses, Tahap 2) uploading to the SAME athlete: same
    path, same IP, different bearer token. Per-user: each parent gets their
    own 2/hour on that one athlete; per-IP, they would share one.
    """
    prog = await _program(test_db)
    owner, athlete, owner_headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    second = await create_test_user(email=f"famsec-{uuid.uuid4().hex[:10]}@example.com")
    test_db.add(RegistrantProfile(
        user_id=second.id, kind="parent", phone="081200000000", relation="Ayah", family_owner_id=owner.id,
    ))
    await test_db.commit()
    second_headers = auth_headers(second)

    def _use(headers):
        csrf = uuid.uuid4().hex
        headers["X-CSRF-Token"] = csrf
        async_client.cookies.set("csrf_token", csrf)

    _use(owner_headers)
    assert (await _upload_photo(async_client, owner_headers, athlete.id, _plain_jpeg())).status_code == 201
    assert (await _upload_photo(async_client, owner_headers, athlete.id, _plain_jpeg())).status_code == 201
    assert (await _upload_photo(async_client, owner_headers, athlete.id, _plain_jpeg())).status_code == 429

    # second parent, same athlete (same URL), same IP, own fresh quota:
    _use(second_headers)
    assert (await _upload_photo(async_client, second_headers, athlete.id, _plain_jpeg())).status_code == 201
    assert (await _upload_photo(async_client, second_headers, athlete.id, _plain_jpeg())).status_code == 201
    assert (await _upload_photo(async_client, second_headers, athlete.id, _plain_jpeg())).status_code == 429
