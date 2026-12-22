"""Profil anak Tahap 3 — Dokumen & Galeri foto: /api/v1/family documents & photos."""
import io
import uuid
from datetime import date, timedelta

import pytest
from PIL import Image
from PIL.TiffImagePlugin import IFDRational
from sqlalchemy import delete, select

from app.api.v1.registration.service import club_today
from app.core import storage
from app.models.audit import AuditLog
from app.models.family import AthleteContact, AthleteFile, AthleteInjury, AthleteProfile
from app.models.notification import Notification
from app.models.registration import Athlete, RegistrantProfile, RegistrationConsent
from app.models.training import Program, Venue
from app.models.user import User

API = "/api/v1/family"


@pytest.fixture(autouse=True)
async def _cleanup(test_db, tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PRIVATE_UPLOAD_DIR", str(tmp_path))
    yield
    await test_db.rollback()
    users = [u for u, in (await test_db.execute(select(User.id).where(User.email.like("famdoc-%@example.com"))))]
    athletes = [a for a, in (await test_db.execute(select(Athlete.id).where(Athlete.account_id.in_(users))))]
    await test_db.execute(delete(AthleteFile).where(AthleteFile.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteContact).where(AthleteContact.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteInjury).where(AthleteInjury.athlete_id.in_(athletes)))
    await test_db.execute(delete(AthleteProfile).where(AthleteProfile.athlete_id.in_(athletes)))
    await test_db.execute(delete(RegistrationConsent).where(RegistrationConsent.athlete_id.in_(athletes)))
    await test_db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athletes)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    progs = [p for p, in (await test_db.execute(select(Program.id).where(Program.name.like("FamDoc prog %"))))]
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(Venue).where(Venue.name.like("FamDoc venue %")))
    await test_db.commit()


async def _program(test_db) -> uuid.UUID:
    venue = Venue(id=uuid.uuid4(), name=f"FamDoc venue {uuid.uuid4().hex[:6]}")
    prog = Program(id=uuid.uuid4(), name=f"FamDoc prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add_all([venue, prog])
    await test_db.commit()
    return prog.id


async def _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, program_id, **kw):
    email = f"famdoc-{uuid.uuid4().hex[:10]}@example.com"
    user = await create_test_user(email=email)
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name=kw.pop("name", "Kayla Putri"),
        birth_date=date(2016, 5, 2), sex="P", experience="none", gear="advice",
        program_id=program_id, status="pending", reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}", media_consent=False,
        **kw,
    )
    test_db.add(athlete)
    await test_db.commit()
    await test_db.refresh(athlete)
    headers = auth_headers(user)
    csrf = uuid.uuid4().hex
    async_client.cookies.set("csrf_token", csrf)
    headers["X-CSRF-Token"] = csrf
    return user, athlete, headers


# ── Fixture images ───────────────────────────────────────────────────────────

def _plain_jpeg(size=(40, 20)) -> bytes:
    img = Image.new("RGB", size, (200, 40, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _jpeg_with_gps_and_orientation() -> bytes:
    """Orientation 6 = rotate 90 CW on display; a blue half marks "right"
    so we can tell the server actually rotated pixels, not just dropped tags.
    """
    img = Image.new("RGB", (40, 20), (255, 0, 0))
    for x in range(20, 40):
        for y in range(20):
            img.putpixel((x, y), (0, 0, 255))
    exif = Image.Exif()
    exif[0x0112] = 6
    gps = exif.get_ifd(0x8825)
    R = IFDRational
    gps[1], gps[2] = "N", (R(6, 1), R(5, 1), R(0, 1))
    gps[3], gps[4] = "E", (R(106, 1), R(50, 1), R(0, 1))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def _png_with_alpha() -> bytes:
    img = Image.new("RGBA", (30, 30), (10, 200, 10, 128))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _bomb_png() -> bytes:
    img = Image.new("RGB", (8000, 8000), (1, 2, 3))  # 64M pixels > 40M guard
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _pdf_bytes() -> bytes:
    return b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


async def _upload_doc(client, headers, athlete_id, key, content, filename="x.jpg", content_type="image/jpeg", **form):
    return await client.put(
        f"{API}/athletes/{athlete_id}/documents/{key}", headers=headers,
        files={"file": (filename, content, content_type)}, data=form,
    )


async def _upload_photo(client, headers, athlete_id, content, filename="x.jpg", content_type="image/jpeg"):
    return await client.post(
        f"{API}/athletes/{athlete_id}/photos", headers=headers, files={"file": (filename, content, content_type)},
    )


# ── Type detection & processing ──────────────────────────────────────────────

async def test_a_fake_jpg_containing_pdf_bytes_is_rejected_for_photos(
    async_client, test_db, create_test_user, auth_headers,
):
    """Gallery photos only ever go through detect_and_process_image — a PDF
    body claiming to be a .jpg is rejected regardless of filename/content-type.
    """
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_photo(async_client, headers, athlete.id, _pdf_bytes(), filename="selfie.jpg")
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "FILE_TYPE_INVALID"


async def test_html_body_is_rejected(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_doc(async_client, headers, athlete.id, "pas_photo", b"<html><body>hi</body></html>")
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "FILE_TYPE_INVALID"


async def test_decompression_bomb_is_rejected(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_doc(async_client, headers, athlete.id, "pas_photo", _bomb_png(), content_type="image/png")
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "FILE_TOO_LARGE"


async def test_size_over_10mb_is_rejected(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    oversized = b"%PDF-1.4\n" + (b"0" * (10 * 1024 * 1024 + 10))
    res = await _upload_doc(
        async_client, headers, athlete.id, "pas_photo", oversized, filename="x.pdf", content_type="application/pdf",
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "FILE_TOO_LARGE"


async def test_gps_exif_is_stripped_and_orientation_applied(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_doc(async_client, headers, athlete.id, "pas_photo", _jpeg_with_gps_and_orientation())
    assert res.status_code == 201, res.text
    doc = res.json()["data"]
    file_res = await async_client.get(f"{API}/athletes/{athlete.id}/documents/pas_photo/file", headers=headers)
    assert file_res.status_code == 200
    out = Image.open(io.BytesIO(file_res.content))
    exif = out.getexif()
    assert 0x0112 not in exif, "orientation tag should be stripped"
    assert 0x8825 not in exif, "GPS IFD pointer should be stripped"
    # source was 40x20 landscape with orientation 6 (rotate 90 cw) -> portrait 20x40
    assert out.width < out.height
    assert doc["file"]["content_type"] == "image/jpeg"


async def test_png_alpha_is_flattened_on_white(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_doc(
        async_client, headers, athlete.id, "pas_photo", _png_with_alpha(), filename="x.png", content_type="image/png",
    )
    assert res.status_code == 201, res.text
    assert res.json()["data"]["file"]["content_type"] == "image/jpeg"


async def test_pdf_magic_accepted_for_documents(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_doc(
        async_client, headers, athlete.id, "birth_cert", _pdf_bytes(), filename="x.pdf", content_type="application/pdf",
    )
    assert res.status_code == 201, res.text
    doc = res.json()["data"]
    assert doc["file"]["is_pdf"] is True


async def test_pdf_detected_by_magic_bytes_even_with_a_lying_content_type(
    async_client, test_db, create_test_user, auth_headers,
):
    """contract §Storage: images are detected 'by decoding with Pillow, not
    by content-type' — the flip side is a real PDF must still be recognised
    even if the client mislabels it, so it isn't wrongly bounced into the
    image pipeline and rejected.
    """
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_doc(
        async_client, headers, athlete.id, "birth_cert", _pdf_bytes(), filename="x.jpg", content_type="image/jpeg",
    )
    assert res.status_code == 201, res.text
    assert res.json()["data"]["file"]["is_pdf"] is True


# ── Health letter valid_until & status buckets ──────────────────────────────

async def test_health_letter_requires_valid_until(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_doc(async_client, headers, athlete.id, "health_letter", _plain_jpeg())
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "VALID_UNTIL_REQUIRED"


async def test_health_letter_too_far_in_future_is_rejected(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    too_far = (club_today() + timedelta(days=365 * 3 + 5)).isoformat()
    res = await _upload_doc(async_client, headers, athlete.id, "health_letter", _plain_jpeg(), valid_until=too_far)
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "VALID_UNTIL_TOO_FAR"


@pytest.mark.parametrize(
    ("offset_days", "expected"),
    [(400, "uploaded"), (10, "expiring"), (-1, "expired")],
)
async def test_health_letter_status_buckets(
    async_client, test_db, create_test_user, auth_headers, offset_days, expected,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    valid_until = (club_today() + timedelta(days=offset_days)).isoformat()
    res = await _upload_doc(async_client, headers, athlete.id, "health_letter", _plain_jpeg(), valid_until=valid_until)
    assert res.status_code == 201, res.text
    assert res.json()["data"]["status"] == expected


# ── Replace / delete removes files ──────────────────────────────────────────

async def test_replace_removes_the_old_file(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = await _upload_doc(async_client, headers, athlete.id, "pas_photo", _plain_jpeg())
    old_id = uuid.UUID(first.json()["data"]["file"]["id"])
    old_path = storage.file_path(athlete.id, old_id, "jpg")
    old_thumb = storage.thumb_path(athlete.id, old_id)
    assert old_path.exists() and old_thumb.exists()

    second = await _upload_doc(async_client, headers, athlete.id, "pas_photo", _plain_jpeg((60, 60)))
    assert second.status_code == 201, second.text
    new_id = uuid.UUID(second.json()["data"]["file"]["id"])
    assert new_id != old_id
    assert not old_path.exists() and not old_thumb.exists()
    assert storage.file_path(athlete.id, new_id, "jpg").exists()

    rows = (await test_db.execute(select(AthleteFile).where(AthleteFile.athlete_id == athlete.id))).scalars().all()
    assert len(rows) == 1


async def test_delete_document_removes_files_and_row(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    up = await _upload_doc(async_client, headers, athlete.id, "pas_photo", _plain_jpeg())
    file_id = uuid.UUID(up.json()["data"]["file"]["id"])
    path = storage.file_path(athlete.id, file_id, "jpg")
    assert path.exists()

    res = await async_client.delete(f"{API}/athletes/{athlete.id}/documents/pas_photo", headers=headers)
    assert res.status_code == 200, res.text
    assert not path.exists()

    again = await async_client.delete(f"{API}/athletes/{athlete.id}/documents/pas_photo", headers=headers)
    assert again.status_code == 404
    assert again.json()["error"]["code"] == "DOCUMENT_NOT_FOUND"


# ── Ownership on every endpoint ──────────────────────────────────────────────

async def test_another_familys_athlete_is_404_on_every_document_endpoint(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, _ = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    _, _, other_headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)

    res = await _upload_doc(async_client, other_headers, athlete.id, "pas_photo", _plain_jpeg())
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await async_client.delete(f"{API}/athletes/{athlete.id}/documents/pas_photo", headers=other_headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await async_client.get(f"{API}/athletes/{athlete.id}/documents/pas_photo/file", headers=other_headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"


async def test_unknown_document_key_is_404(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_doc(async_client, headers, athlete.id, "not_a_key", _plain_jpeg())
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DOCUMENT_NOT_FOUND"


# ── Second parent full access ────────────────────────────────────────────────

async def test_second_linked_parent_has_full_document_access(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    owner, athlete, _ = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    second = await create_test_user(email=f"famdoc-{uuid.uuid4().hex[:10]}@example.com")
    test_db.add(RegistrantProfile(user_id=second.id, kind="parent", phone="081200000000", relation="Ayah", family_owner_id=owner.id))
    await test_db.commit()
    headers2 = auth_headers(second)
    csrf = uuid.uuid4().hex
    async_client.cookies.set("csrf_token", csrf)
    headers2["X-CSRF-Token"] = csrf

    res = await _upload_doc(async_client, headers2, athlete.id, "pas_photo", _plain_jpeg())
    assert res.status_code == 201, res.text


# ── Headers on file responses ───────────────────────────────────────────────

async def test_document_file_headers(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    await _upload_doc(async_client, headers, athlete.id, "birth_cert", _pdf_bytes(), filename="x.pdf", content_type="application/pdf")
    res = await async_client.get(f"{API}/athletes/{athlete.id}/documents/birth_cert/file", headers=headers)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["content-security-policy"] == "sandbox"
    assert 'filename="Akta kelahiran.pdf"' in res.headers["content-disposition"]


# ── Gallery: limit, cover rules ──────────────────────────────────────────────

async def test_first_photo_becomes_cover_automatically(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    res = await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())
    assert res.status_code == 201, res.text
    assert res.json()["data"]["is_cover"] is True

    detail = await async_client.get(f"{API}/athletes/{athlete.id}", headers=headers)
    assert detail.json()["data"]["cover"]["id"] == res.json()["data"]["id"]
    assert detail.json()["data"]["photo_count"] == 1


async def test_photo_limit_of_20(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    for _ in range(20):
        res = await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())
        assert res.status_code == 201, res.text
    res = await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "PHOTO_LIMIT"


async def test_delete_cover_photo_promotes_the_newest_remaining(
    async_client, test_db, create_test_user, auth_headers,
):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).json()["data"]
    second = (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).json()["data"]
    assert first["is_cover"] is True and second["is_cover"] is False

    res = await async_client.delete(f"{API}/athletes/{athlete.id}/photos/{first['id']}", headers=headers)
    assert res.status_code == 200, res.text

    photos = (await async_client.get(f"{API}/athletes/{athlete.id}/photos", headers=headers)).json()["data"]
    assert len(photos) == 1
    assert photos[0]["id"] == second["id"]
    assert photos[0]["is_cover"] is True


async def test_set_cover_unsets_the_previous_one(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    first = (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).json()["data"]
    second = (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).json()["data"]

    res = await async_client.put(f"{API}/athletes/{athlete.id}/photos/{second['id']}/cover", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["is_cover"] is True

    photos = {p["id"]: p for p in (await async_client.get(f"{API}/athletes/{athlete.id}/photos", headers=headers)).json()["data"]}
    assert photos[first["id"]]["is_cover"] is False
    assert photos[second["id"]]["is_cover"] is True


async def test_delete_photo_removes_files(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    photo = (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).json()["data"]
    photo_id = uuid.UUID(photo["id"])
    full = storage.file_path(athlete.id, photo_id, "jpg")
    thumb = storage.thumb_path(athlete.id, photo_id)
    assert full.exists() and thumb.exists()

    res = await async_client.delete(f"{API}/athletes/{athlete.id}/photos/{photo_id}", headers=headers)
    assert res.status_code == 200, res.text
    assert not full.exists() and not thumb.exists()


async def test_another_familys_athlete_photo_is_404(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    photo = (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).json()["data"]
    _, _, other_headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)

    res = await async_client.get(f"{API}/athletes/{athlete.id}/photos", headers=other_headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await _upload_photo(async_client, other_headers, athlete.id, _plain_jpeg())
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"

    res = await async_client.get(f"{API}/athletes/{athlete.id}/photos/{photo['id']}/file", headers=other_headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "ATHLETE_NOT_FOUND"


async def test_sibling_athletes_photo_is_404_via_the_wrong_athlete_url(
    async_client, test_db, create_test_user, auth_headers,
):
    """Two children of the SAME family: one parent, two athletes. Using
    athlete A's url with athlete B's photo id must 404 — ownership of the
    athlete in the URL is not enough, the photo must belong to THAT athlete.
    """
    prog = await _program(test_db)
    user, athlete_a, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    athlete_b = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name="Adik Konkuren",
        birth_date=date(2018, 3, 1), sex="L", experience="none", gear="advice",
        program_id=prog, status="pending", reg_no=f"REG-2612-{uuid.uuid4().hex[:4]}", media_consent=False,
    )
    test_db.add(athlete_b)
    await test_db.commit()
    await test_db.refresh(athlete_b)

    photo_b = (await _upload_photo(async_client, headers, athlete_b.id, _plain_jpeg())).json()["data"]

    res = await async_client.get(f"{API}/athletes/{athlete_a.id}/photos/{photo_b['id']}/file", headers=headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "PHOTO_NOT_FOUND"

    res = await async_client.put(f"{API}/athletes/{athlete_a.id}/photos/{photo_b['id']}/cover", headers=headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "PHOTO_NOT_FOUND"

    res = await async_client.delete(f"{API}/athletes/{athlete_a.id}/photos/{photo_b['id']}", headers=headers)
    assert res.status_code == 404 and res.json()["error"]["code"] == "PHOTO_NOT_FOUND"

    # The photo is untouched: still fetchable via its real (sibling B) URL.
    res = await async_client.get(f"{API}/athletes/{athlete_b.id}/photos/{photo_b['id']}/file", headers=headers)
    assert res.status_code == 200


async def test_thumb_vs_full_size_param(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    photo = (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg((900, 600)))).json()["data"]

    full = await async_client.get(f"{API}/athletes/{athlete.id}/photos/{photo['id']}/file?size=full", headers=headers)
    thumb = await async_client.get(f"{API}/athletes/{athlete.id}/photos/{photo['id']}/file?size=thumb", headers=headers)
    assert full.status_code == thumb.status_code == 200
    assert Image.open(io.BytesIO(full.content)).size == (900, 600)
    assert Image.open(io.BytesIO(thumb.content)).size == (480, 320)


async def test_list_athletes_cover_photo_id(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    photo = (await _upload_photo(async_client, headers, athlete.id, _plain_jpeg())).json()["data"]
    res = await async_client.get(f"{API}/athletes", headers=headers)
    assert res.json()["data"][0]["cover_photo_id"] == photo["id"]


# ── Audit never leaks file content or names ─────────────────────────────────

async def test_audit_entry_has_no_filenames_or_content(async_client, test_db, create_test_user, auth_headers):
    prog = await _program(test_db)
    _, athlete, headers = await _parent_with_athlete(async_client, test_db, create_test_user, auth_headers, prog)
    await _upload_doc(async_client, headers, athlete.id, "pas_photo", _plain_jpeg(), filename="rahasia-anak.jpg")
    row = (
        await test_db.execute(select(AuditLog).where(AuditLog.module == "family", AuditLog.action == "upload_document"))
    ).scalars().first()
    assert row is not None
    assert "rahasia-anak" not in str(row.new_value)
    assert set(row.new_value.keys()) == {"kind", "content_type", "size_bucket"}
