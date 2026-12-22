"""Postgres-only concurrency tests for Profil anak Tahap 3 (Dokumen & Galeri foto).

Same reasoning as tests/test_family_concurrency.py: SQLite has no real second
connection, so these races need two actual connections on actual row locks /
unique constraints. Skipped unless PG_CONCURRENCY_URL is set, pointed at a
MIGRATED throwaway database (never `t`, never a container named allstar-*):

    PG_CONCURRENCY_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/tc_galeri \\
        uv run pytest tests/test_family_files_concurrency.py -q -s

Every row this file creates is deleted again at teardown, by exact id.
"""
import asyncio
import io
import os
import uuid
from datetime import date
from unittest.mock import patch

import pytest
from PIL import Image
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1.family import service
from app.core.exceptions import AppException
from app.core.security import hash_password
from app.models.family import AthleteFile
from app.models.registration import Athlete, RegistrantProfile
from app.models.training import Program, Venue
from app.models.user import User

PG_URL = os.environ.get("PG_CONCURRENCY_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set PG_CONCURRENCY_URL to run concurrency tests against a throwaway db")


class _FakeUpload:
    """Just enough of fastapi.UploadFile for storage.read_upload_capped."""

    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)

    async def read(self, n: int) -> bytes:
        return self._buf.read(n)


def _jpeg_bytes(size=(40, 20)) -> bytes:
    img = Image.new("RGB", size, (10, 20, 30))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def widen_the_document_upload_race_window():
    """Force the first concurrent upload to hold the athlete FOR UPDATE lock
    (acquired in _own_athlete_for_update, before this call) a little longer,
    so the second request really has to wait on the lock — not just win by
    being slower anyway — before it sees the first's committed row and does
    a replace instead of a conflicting insert.
    """
    orig = service._get_document

    async def _slow(db, athlete_id, key):
        out = await orig(db, athlete_id, key)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_get_document", new=_slow):
        yield


@pytest.fixture
def widen_the_photo_count_race_window():
    orig = service._gallery_count

    async def _slow(db, athlete_id):
        out = await orig(db, athlete_id)
        await asyncio.sleep(0.2)
        return out

    with patch.object(service, "_gallery_count", new=_slow):
        yield


@pytest.fixture
async def pg_setup(tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PRIVATE_UPLOAD_DIR", str(tmp_path))
    engine = create_async_engine(PG_URL, pool_size=10, max_overflow=5)
    Session: async_sessionmaker[AsyncSession] = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    made = {"user_ids": [], "program_ids": [], "venue_ids": [], "athlete_ids": []}

    yield Session, made

    async with Session() as s:
        await s.execute(delete(AthleteFile).where(AthleteFile.athlete_id.in_(made["athlete_ids"])))
        await s.execute(delete(Athlete).where(Athlete.id.in_(made["athlete_ids"])))
        await s.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(made["user_ids"])))
        await s.execute(delete(Program).where(Program.id.in_(made["program_ids"])))
        await s.execute(delete(Venue).where(Venue.id.in_(made["venue_ids"])))
        await s.execute(delete(User).where(User.id.in_(made["user_ids"])))
        await s.commit()
    await engine.dispose()


async def _make_registrant(Session, made):
    async with Session() as s:
        venue = Venue(id=uuid.uuid4(), name=f"FamFilesConc venue {uuid.uuid4().hex[:6]}")
        prog = Program(id=uuid.uuid4(), name=f"FamFilesConc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
        s.add_all([venue, prog])
        await s.flush()
        user = User(
            id=uuid.uuid4(), name="Orang Tua Konkuren", email=f"famfilesconc-{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
        )
        s.add(user)
        await s.flush()
        s.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
        athlete = Athlete(
            id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Anak Konkuren {uuid.uuid4().hex[:6]}",
            birth_date=date(2016, 5, 2), sex="L", experience="none", gear="advice", program_id=prog.id,
            status="pending", reg_no=f"REG-FFC-{uuid.uuid4().hex[:6]}", media_consent=False,
        )
        s.add(athlete)
        await s.commit()
        made["user_ids"].append(user.id)
        made["program_ids"].append(prog.id)
        made["venue_ids"].append(venue.id)
        made["athlete_ids"].append(athlete.id)
        await s.refresh(athlete)
        return user, athlete


async def _outcome(coro):
    try:
        result = await coro
        return "ok", result
    except AppException as exc:
        return "error", exc.code


# ── 1. Two concurrent first uploads of the same document key: one row ───────

@pytest.mark.asyncio
async def test_two_concurrent_first_uploads_of_the_same_doc_key_leave_one_row(
    pg_setup, widen_the_document_upload_race_window,
):
    Session, made = pg_setup
    user, athlete = await _make_registrant(Session, made)

    async def _upload():
        async with Session() as s:
            u = await s.get(User, user.id)
            return await service.upload_document(s, u, athlete.id, "pas_photo", _FakeUpload(_jpeg_bytes()), None)

    results = await asyncio.gather(_outcome(_upload()), _outcome(_upload()))
    statuses = [r[0] for r in results]
    # The athlete FOR UPDATE lock (service._own_athlete_for_update) serializes
    # the two calls completely: both succeed — the second sees the first's
    # committed row and replaces it — never a raw unique-constraint race.
    assert statuses == ["ok", "ok"], results

    async with Session() as s:
        rows = (
            await s.execute(select(AthleteFile).where(AthleteFile.athlete_id == athlete.id, AthleteFile.kind == "pas_photo"))
        ).scalars().all()
        assert len(rows) == 1, f"two rows for the same document key: {rows}"


# ── 2. Two concurrent photo uploads at 19 existing: exactly one succeeds ────

@pytest.mark.asyncio
async def test_two_concurrent_photo_uploads_at_the_cap_exactly_one_wins(
    pg_setup, widen_the_photo_count_race_window,
):
    Session, made = pg_setup
    user, athlete = await _make_registrant(Session, made)
    async with Session() as s:
        u = await s.get(User, user.id)
        for _ in range(19):
            await service.add_photo(s, u, athlete.id, _FakeUpload(_jpeg_bytes()))

    async def _add():
        async with Session() as s:
            u = await s.get(User, user.id)
            return await service.add_photo(s, u, athlete.id, _FakeUpload(_jpeg_bytes()))

    results = await asyncio.gather(_outcome(_add()), _outcome(_add()))
    statuses = [r[0] for r in results]
    assert statuses.count("ok") == 1, results
    assert statuses.count("error") == 1, results
    assert results[statuses.index("error")][1] == "PHOTO_LIMIT"

    async with Session() as s:
        count = len((
            await s.execute(select(AthleteFile.id).where(AthleteFile.athlete_id == athlete.id, AthleteFile.kind == "gallery"))
        ).all())
        assert count == 20, f"the cap let {count} photos through, not 20"
