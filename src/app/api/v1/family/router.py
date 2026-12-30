"""/api/v1/family — Profil anak, Tahap 1 (desain v6, papan 3.8 / 3.8b).

A parent's own view of each child's profile. Authentication mirrors
registration/router.py's `_me`: the signed-in registrant account, not a
permission — ownership is decided by `service._own_athlete`.
"""
import uuid
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from slowapi.util import get_remote_address
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from app.api.deps import get_db
from app.api.v1.auth import email as email_service
from app.api.v1.auth.oauth import _issue_tokens
from app.api.v1.auth.router import limiter  # one limiter: tests switch it off in one place
from app.api.v1.family import home_service, service
from app.api.v1.finance import payments_service
from app.api.v1.registration.router import _me, _set_session
from app.api.v1.registration.service import family_root_id
from app.core import storage
from app.core.audit import audit_after_commit
from app.core.config import settings
from app.core.exceptions import AppException
from app.core.security import decode_token
from app.models.user import User
from app.schemas.auth import TokenResponse, UserBriefResponse
from app.schemas.common import SuccessResponse
from app.schemas.family import (
    AcceptLoginIn,
    AcceptNewIn,
    AthleteDetailOut,
    AthleteSummaryOut,
    ConsentIn,
    ContactIn,
    ContactOut,
    DocumentOut,
    FamilyMembersOut,
    InjuryIn,
    InjuryOut,
    InvitationCreateIn,
    InvitationCreateOut,
    InvitationLookupOut,
    MeasurementIn,
    MeasurementsPageOut,
    MeasurementUpdateIn,
    PhotoOut,
    PointOut,
    RaceFileOut,
    RaceOut,
    RaceResultIn,
    RaceResultUpdateIn,
    RacesPageOut,
    RaceUpdateIn,
)
from app.schemas.family_home import AthleteHomeOut
from app.schemas.finance import DispensationRequestIn, ParentPaymentsPageOut, SubmitPaymentOut
from app.schemas.schedule import AttendanceOut, IzinIn, ScheduleItemOut, ScheduleOut

router = APIRouter(prefix="/family", tags=["family"])


async def _audit(db, request, user, action, entity_id, new_value):
    """Audit a family write: field names only — never health/address/phone values."""
    await audit_after_commit(
        db, action=action, module="family", user_id=user.id, entity_id=str(entity_id),
        new_value=new_value, request=request,
    )


@router.get("/athletes", response_model=SuccessResponse[list[AthleteSummaryOut]])
async def list_athletes(user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await service.list_family_athletes(db, user), message="OK")


@router.get("/athletes/{athlete_id}", response_model=SuccessResponse[AthleteDetailOut])
async def athlete_detail(athlete_id: uuid.UUID, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await service.get_athlete_detail(db, user, athlete_id), message="OK")


# ── Beranda atlet/orang tua, Tahap A (kontrak beranda-atlet.md) ─────────────

@router.get("/athletes/{athlete_id}/home", response_model=SuccessResponse[AthleteHomeOut])
async def athlete_home(athlete_id: uuid.UUID, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await home_service.get_athlete_home(db, user, athlete_id), message="OK")


@router.put("/athletes/{athlete_id}/sections/{section}", response_model=SuccessResponse[AthleteDetailOut])
async def update_section(
    athlete_id: uuid.UUID, section: str, body: dict, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    data, changed = await service.update_section(db, user, athlete_id, section, body)
    await _audit(db, request, user, "update_section", athlete_id, {"section": section, "fields": changed})
    return SuccessResponse(data=data, message="Data disimpan")


@router.post("/athletes/{athlete_id}/contacts", response_model=SuccessResponse[ContactOut], status_code=201)
async def add_contact(
    athlete_id: uuid.UUID, body: ContactIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    contact = await service.add_contact(db, user, athlete_id, body)
    await _audit(db, request, user, "create_contact", contact.id, {"fields": list(ContactIn.model_fields.keys())})
    return SuccessResponse(
        data=ContactOut(
            id=contact.id, name=contact.name, relation=contact.relation, phone=contact.phone,
            can_pickup=contact.can_pickup, emergency_order=contact.emergency_order, note=contact.note,
            created_at=contact.created_at, updated_at=contact.updated_at,
        ),
        message="Kontak ditambahkan",
    )


@router.put("/athletes/{athlete_id}/contacts/{contact_id}", response_model=SuccessResponse[ContactOut])
async def update_contact(
    athlete_id: uuid.UUID, contact_id: uuid.UUID, body: ContactIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    contact, changed = await service.update_contact(db, user, athlete_id, contact_id, body)
    await _audit(db, request, user, "update_contact", contact.id, {"fields": changed})
    return SuccessResponse(
        data=ContactOut(
            id=contact.id, name=contact.name, relation=contact.relation, phone=contact.phone,
            can_pickup=contact.can_pickup, emergency_order=contact.emergency_order, note=contact.note,
            created_at=contact.created_at, updated_at=contact.updated_at,
        ),
        message="Kontak disimpan",
    )


@router.delete("/athletes/{athlete_id}/contacts/{contact_id}", response_model=SuccessResponse[None])
async def delete_contact(
    athlete_id: uuid.UUID, contact_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    await service.delete_contact(db, user, athlete_id, contact_id)
    await _audit(db, request, user, "delete_contact", contact_id, {"fields": []})
    return SuccessResponse(data=None, message="Kontak dihapus")


@router.post("/athletes/{athlete_id}/injuries", response_model=SuccessResponse[InjuryOut], status_code=201)
async def report_injury(
    athlete_id: uuid.UUID, body: InjuryIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    injury = await service.add_injury(db, user, athlete_id, body)
    await _audit(db, request, user, "report_injury", injury.id, {"fields": list(InjuryIn.model_fields.keys())})
    return SuccessResponse(
        data=InjuryOut(
            id=injury.id, occurred_on=injury.occurred_on, what=injury.what, care=injury.care,
            source=injury.source, status=injury.status, created_at=injury.created_at,
        ),
        message="Laporan cedera terkirim",
    )


@router.put("/athletes/{athlete_id}/consents", response_model=SuccessResponse[None])
async def set_consent(
    athlete_id: uuid.UUID, body: ConsentIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    await service.set_consent(db, user, athlete_id, body)
    await _audit(db, request, user, "set_consent", athlete_id, {"kind": body.kind, "granted": body.granted})
    return SuccessResponse(data=None, message="Izin disimpan")


# ── Dokumen & Galeri foto, Tahap 3 (desain v6, papan 3.x Profil anak) ───────

def _parse_valid_until(raw: str | None) -> date | None:
    if raw is None or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        raise AppException("VALIDATION_ERROR", "Format tanggal salah. Gunakan YYYY-MM-DD.", 422) from None


def _user_or_ip_key(request: Request) -> str:
    """Rate-limit key: the authenticated user id, falling back to the remote
    address when there is no valid bearer token. Per-user (not per-IP) so one
    IP shared by many parents (same household, same wifi) doesn't throttle
    them as one, and so one parent can't dodge the cap by switching devices.

    Decodes the same Authorization header `get_current_user` already decodes
    (app/api/deps.py) — this never trusts an unverified token: decode_token
    checks the signature, same as every other authenticated request.
    """
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            payload = decode_token(auth[len("Bearer "):])
        except ValueError:
            payload = None
        if payload and payload.get("sub"):
            return f"user:{payload['sub']}"
    return get_remote_address(request)


def _upload_rate_limit() -> str:
    """A callable, not a plain string, so tests can monkeypatch
    settings.UPLOAD_RATE_LIMIT to something low and prove the 429 fires
    without sending 60+ real uploads.
    """
    return settings.UPLOAD_RATE_LIMIT


def _serve_file(path: Path, content_type: str, filename: str) -> StreamingResponse:
    """contract §Storage: private, no-store, nosniff, inline with an ASCII
    filename built only from a label we chose server-side — and a PDF
    sandbox CSP, since a stored PDF is otherwise rendered inline by the browser.
    """
    if not path.exists():
        raise AppException("FILE_NOT_FOUND", "Berkas tidak ditemukan.", 404)
    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="{filename}"',
    }
    if content_type == "application/pdf":
        headers["Content-Security-Policy"] = "sandbox"

    def _iter():
        with open(path, "rb") as f:
            yield from iter(lambda: f.read(65536), b"")

    return StreamingResponse(_iter(), media_type=content_type, headers=headers)


@router.put(
    "/athletes/{athlete_id}/documents/{key}", response_model=SuccessResponse[DocumentOut], status_code=201,
)
@limiter.limit(_upload_rate_limit, key_func=_user_or_ip_key)
async def upload_document(
    athlete_id: uuid.UUID, key: str, request: Request,
    file: UploadFile = File(...), valid_until: str | None = Form(None),
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    parsed_valid_until = _parse_valid_until(valid_until)
    result = await service.upload_document(db, user, athlete_id, key, file, parsed_valid_until)
    await _audit(
        db, request, user, "replace_document" if result.replaced else "upload_document", result.file.id,
        {"kind": key, "content_type": result.file.content_type, "size_bucket": storage.size_bucket(result.file.size_bytes)},
    )
    return SuccessResponse(data=service.document_out(result.file, key), message="Dokumen disimpan")


@router.delete("/athletes/{athlete_id}/documents/{key}", response_model=SuccessResponse[None])
async def delete_document(
    athlete_id: uuid.UUID, key: str, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    deleted = await service.delete_document(db, user, athlete_id, key)
    await _audit(db, request, user, "delete_document", deleted.id, {"kind": key})
    return SuccessResponse(data=None, message="Dokumen dihapus")


@router.get("/athletes/{athlete_id}/documents/{key}/file")
async def document_file(
    athlete_id: uuid.UUID, key: str, user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    file_row, path = await service.get_document_file(db, user, athlete_id, key)
    return _serve_file(path, file_row.content_type, f"{service.document_label(key)}.{file_row.ext}")


@router.get("/athletes/{athlete_id}/photos", response_model=SuccessResponse[list[PhotoOut]])
async def list_photos(athlete_id: uuid.UUID, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    rows = await service.list_photos(db, user, athlete_id)
    return SuccessResponse(data=[service.photo_out(r) for r in rows], message="OK")


@router.post("/athletes/{athlete_id}/photos", response_model=SuccessResponse[PhotoOut], status_code=201)
@limiter.limit(_upload_rate_limit, key_func=_user_or_ip_key)
async def add_photo(
    athlete_id: uuid.UUID, request: Request, file: UploadFile = File(...),
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    row = await service.add_photo(db, user, athlete_id, file)
    await _audit(
        db, request, user, "upload_photo", row.id,
        {"kind": "gallery", "content_type": row.content_type, "size_bucket": storage.size_bucket(row.size_bytes)},
    )
    return SuccessResponse(data=service.photo_out(row), message="Foto ditambahkan")


@router.put("/athletes/{athlete_id}/photos/{photo_id}/cover", response_model=SuccessResponse[PhotoOut])
async def set_cover(
    athlete_id: uuid.UUID, photo_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    row = await service.set_cover(db, user, athlete_id, photo_id)
    await _audit(db, request, user, "set_cover", row.id, {"kind": "gallery"})
    return SuccessResponse(data=service.photo_out(row), message="Foto utama diperbarui")


@router.delete("/athletes/{athlete_id}/photos/{photo_id}", response_model=SuccessResponse[None])
async def delete_photo(
    athlete_id: uuid.UUID, photo_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    row = await service.delete_photo(db, user, athlete_id, photo_id)
    await _audit(db, request, user, "delete_photo", row.id, {"kind": "gallery"})
    return SuccessResponse(data=None, message="Foto dihapus")


@router.get("/athletes/{athlete_id}/photos/{photo_id}/file")
async def photo_file(
    athlete_id: uuid.UUID, photo_id: uuid.UUID, size: str = "full",
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    if size not in ("thumb", "full"):
        raise AppException("VALIDATION_ERROR", "Parameter size tidak valid.", 422)
    file_row, path = await service.get_photo_file(db, user, athlete_id, photo_id, size)
    ext = "jpg" if size == "thumb" else file_row.ext
    return _serve_file(path, file_row.content_type, f"foto.{ext}")


# ── Riwayat lomba (desain v6, papan 3.6) ────────────────────────────────────

def _race_audit(db, request, user, action, entity_id, new_value):
    """Audit a race write: event keys / field names / booleans only — never
    the race name, location, coach_note or free-text result (contract §API).
    """
    return _audit(db, request, user, action, entity_id, new_value)


@router.get("/athletes/{athlete_id}/races", response_model=SuccessResponse[RacesPageOut])
async def list_races(athlete_id: uuid.UUID, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await service.get_races(db, user, athlete_id), message="OK")


@router.post("/athletes/{athlete_id}/races/results", response_model=SuccessResponse[RaceOut], status_code=201)
async def add_race_result(
    athlete_id: uuid.UUID, body: RaceResultIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    race_out, was_new_race = await service.add_race_result(db, user, athlete_id, body)
    await _race_audit(
        db, request, user, "report_race_result", race_out.id,
        {"event": body.event, "is_new_race": was_new_race, "has_medal": body.medal is not None},
    )
    return SuccessResponse(data=race_out, message="Hasil lomba disimpan")


@router.patch("/athletes/{athlete_id}/races/{race_id}", response_model=SuccessResponse[RaceOut])
async def update_race(
    athlete_id: uuid.UUID, race_id: uuid.UUID, body: RaceUpdateIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    race_out, changed = await service.update_race(db, user, athlete_id, race_id, body)
    await _race_audit(db, request, user, "update_race", race_out.id, {"fields": changed})
    return SuccessResponse(data=race_out, message="Lomba diperbarui")


@router.patch(
    "/athletes/{athlete_id}/races/{race_id}/results/{result_id}", response_model=SuccessResponse[RaceOut],
)
async def update_race_result(
    athlete_id: uuid.UUID, race_id: uuid.UUID, result_id: uuid.UUID, body: RaceResultUpdateIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    race_out, changed = await service.update_race_result(db, user, athlete_id, race_id, result_id, body)
    await _race_audit(db, request, user, "update_race_result", result_id, {"fields": changed})
    return SuccessResponse(data=race_out, message="Hasil lomba diperbarui")


@router.delete(
    "/athletes/{athlete_id}/races/{race_id}/results/{result_id}", response_model=SuccessResponse[None],
)
async def delete_race_result(
    athlete_id: uuid.UUID, race_id: uuid.UUID, result_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    deleted_race_id, race_deleted = await service.delete_race_result(db, user, athlete_id, race_id, result_id)
    await _race_audit(db, request, user, "delete_race_result", result_id, {"race_deleted": race_deleted})
    return SuccessResponse(
        data=None, message="Lomba dihapus" if race_deleted else "Hasil lomba dihapus",
    )


@router.delete("/athletes/{athlete_id}/races/{race_id}", response_model=SuccessResponse[None])
async def delete_race(
    athlete_id: uuid.UUID, race_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    await service.delete_race(db, user, athlete_id, race_id)
    await _race_audit(db, request, user, "delete_race", race_id, {})
    return SuccessResponse(data=None, message="Lomba dihapus")


@router.post(
    "/athletes/{athlete_id}/races/{race_id}/files", response_model=SuccessResponse[RaceFileOut], status_code=201,
)
@limiter.limit(_upload_rate_limit, key_func=_user_or_ip_key)
async def add_race_file(
    athlete_id: uuid.UUID, race_id: uuid.UUID, request: Request, file: UploadFile = File(...),
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    row, idx = await service.add_race_file(db, user, athlete_id, race_id, file)
    await _race_audit(
        db, request, user, "upload_race_file", row.id,
        {"kind": "race", "content_type": row.content_type, "size_bucket": storage.size_bucket(row.size_bytes)},
    )
    return SuccessResponse(data=service.race_file_out(row, idx), message="Lampiran ditambahkan")


@router.delete(
    "/athletes/{athlete_id}/races/{race_id}/files/{file_id}", response_model=SuccessResponse[None],
)
async def delete_race_file(
    athlete_id: uuid.UUID, race_id: uuid.UUID, file_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    await service.delete_race_file(db, user, athlete_id, race_id, file_id)
    await _race_audit(db, request, user, "delete_race_file", file_id, {"kind": "race"})
    return SuccessResponse(data=None, message="Lampiran dihapus")


@router.get("/athletes/{athlete_id}/races/{race_id}/files/{file_id}")
async def race_file(
    athlete_id: uuid.UUID, race_id: uuid.UUID, file_id: uuid.UUID,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    file_row, path = await service.get_race_file(db, user, athlete_id, race_id, file_id)
    ext = "jpg" if file_row.has_thumb else file_row.ext
    return _serve_file(path, file_row.content_type, f"lampiran-lomba.{ext}")


# ── Komposisi tubuh (desain v6, papan 3.5) ──────────────────────────────────

def _measurement_audit(db, request, user, action, entity_id, new_value):
    """Audit a measurement write: field names / has_* flags only — never the

    recorded numbers or 'diukur oleh' free text (contract §API).
    """
    return _audit(db, request, user, action, entity_id, new_value)


@router.get("/athletes/{athlete_id}/measurements", response_model=SuccessResponse[MeasurementsPageOut])
async def list_measurements(athlete_id: uuid.UUID, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await service.get_measurements(db, user, athlete_id), message="OK")


@router.post("/athletes/{athlete_id}/measurements", response_model=SuccessResponse[PointOut], status_code=201)
async def add_measurement(
    athlete_id: uuid.UUID, body: MeasurementIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    point = await service.add_measurement(db, user, athlete_id, body)
    await _measurement_audit(
        db, request, user, "add_measurement", point.id,
        {
            "has_height": body.height_cm is not None, "has_fat": body.fat_pct is not None,
            "has_muscle": body.muscle_kg is not None, "has_skeletal": body.skeletal_kg is not None,
            "has_measured_by": body.measured_by is not None,
        },
    )
    return SuccessResponse(data=point, message="Pengukuran disimpan")


@router.patch("/athletes/{athlete_id}/measurements/{measurement_id}", response_model=SuccessResponse[PointOut])
async def update_measurement(
    athlete_id: uuid.UUID, measurement_id: uuid.UUID, body: MeasurementUpdateIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    point, changed = await service.update_measurement(db, user, athlete_id, measurement_id, body)
    await _measurement_audit(db, request, user, "update_measurement", point.id, {"fields": changed})
    return SuccessResponse(data=point, message="Pengukuran diperbarui")


@router.delete("/athletes/{athlete_id}/measurements/{measurement_id}", response_model=SuccessResponse[None])
async def delete_measurement(
    athlete_id: uuid.UUID, measurement_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    await service.delete_measurement(db, user, athlete_id, measurement_id)
    await _measurement_audit(db, request, user, "delete_measurement", measurement_id, {})
    return SuccessResponse(data=None, message="Pengukuran dihapus")


# ── Keluarga & akses, Tahap 2: anggota & undangan (papan 3.8/3.8b) ──────────

@router.get("/members", response_model=SuccessResponse[FamilyMembersOut])
async def members(user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await service.get_members(db, user), message="OK")


@router.post("/invitations", response_model=SuccessResponse[InvitationCreateOut], status_code=201)
async def create_invitation(
    body: InvitationCreateIn, request: Request, user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    inv, raw_token = await service.create_invitation(db, user, body.email)
    await _audit(db, request, user, "invite", inv.id, {"relation": inv.relation})
    root = await family_root_id(db, user.id)
    email_sent = True
    try:
        names = await service.family_children_first_names(db, root)
        await email_service.send_family_invitation_email(inv.email, raw_token, user.name, names)
    except Exception:  # noqa: BLE001
        email_sent = False
    return SuccessResponse(
        data=InvitationCreateOut(
            id=inv.id, email=inv.email, relation=inv.relation, status="pending",
            expires_at=inv.expires_at, invited_by_name=user.name, email_sent=email_sent,
        ),
        message="Undangan dikirim" if email_sent else "Undangan dibuat, tapi email belum terkirim",
    )


@router.post("/invitations/{invitation_id}/resend", response_model=SuccessResponse[InvitationCreateOut])
async def resend_invitation(
    invitation_id: uuid.UUID, request: Request, user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    inv, raw_token = await service.resend_invitation(db, user, invitation_id)
    await _audit(db, request, user, "resend_invite", inv.id, {"relation": inv.relation})
    root = await family_root_id(db, user.id)
    email_sent = True
    try:
        names = await service.family_children_first_names(db, root)
        await email_service.send_family_invitation_email(inv.email, raw_token, user.name, names)
    except Exception:  # noqa: BLE001
        email_sent = False
    return SuccessResponse(
        data=InvitationCreateOut(
            id=inv.id, email=inv.email, relation=inv.relation, status="pending",
            expires_at=inv.expires_at, invited_by_name=user.name, email_sent=email_sent,
        ),
        message="Undangan dikirim ulang" if email_sent else "Undangan diperbarui, tapi email belum terkirim",
    )


@router.delete("/invitations/{invitation_id}", response_model=SuccessResponse[None])
async def cancel_invitation(
    invitation_id: uuid.UUID, request: Request, user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    await service.cancel_invitation(db, user, invitation_id)
    await _audit(db, request, user, "cancel_invite", invitation_id, {})
    return SuccessResponse(data=None, message="Undangan dibatalkan")


# ── Publik: terima undangan (desain v6, papan 2.3) ──────────────────────────

@router.get("/invitations/lookup", response_model=SuccessResponse[InvitationLookupOut])
@limiter.limit("30/minute")
async def lookup_invitation(request: Request, token: str, db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await service.lookup_invitation(db, token), message="OK")


def _accept_response(user: User, access_token: str, raw_refresh: str, response: Response) -> SuccessResponse:
    _set_session(response, raw_refresh)
    return SuccessResponse(
        data=TokenResponse(access_token=access_token, user=UserBriefResponse.model_validate(user)),
        message="Undangan diterima",
    )


@router.post("/invitations/accept/new", response_model=SuccessResponse[TokenResponse], status_code=201)
@limiter.limit("5/hour")
async def accept_new(
    request: Request, response: Response, body: AcceptNewIn, db: AsyncSession = Depends(get_db),
):
    user = await service.accept_new(db, body.token, body.name, body.phone, body.password)
    access_token, raw_refresh = await _issue_tokens(db, user)
    await audit_after_commit(
        db, action="accept_invite", module="family", user_id=user.id, entity_id=str(user.id),
        new_value={}, request=request, refresh=(user,),
    )
    return _accept_response(user, access_token, raw_refresh, response)


@router.post("/invitations/accept/login", response_model=SuccessResponse[TokenResponse])
@limiter.limit("10/minute")
async def accept_login(
    request: Request, response: Response, body: AcceptLoginIn, db: AsyncSession = Depends(get_db),
):
    user = await service.accept_login(db, body.token, body.email, body.password)
    access_token, raw_refresh = await _issue_tokens(db, user)
    await audit_after_commit(
        db, action="accept_invite", module="family", user_id=user.id, entity_id=str(user.id),
        new_value={}, request=request, refresh=(user,),
    )
    return _accept_response(user, access_token, raw_refresh, response)


# ── Pembayaran, Keuangan Tahap 3 (kontrak pembayaran.md, Pembayaran.dc.html) ─


@router.get("/payments", response_model=SuccessResponse[ParentPaymentsPageOut])
async def get_payments(user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await payments_service.get_parent_payments(db, user))


@router.post("/payments", response_model=SuccessResponse[SubmitPaymentOut], status_code=201)
@limiter.limit(_upload_rate_limit, key_func=_user_or_ip_key)
async def submit_payment(
    request: Request,
    invoice_ids: list[uuid.UUID] = Form(...),
    sender_name: str = Form(...),
    transfer_date: date = Form(...),
    file: UploadFile = File(...),
    user: User = Depends(_me),
    db: AsyncSession = Depends(get_db),
):
    result = await payments_service.submit_payment(db, user, invoice_ids, sender_name, transfer_date, file)
    await _audit(
        db, request, user, "submit_payment", result.id,
        {"invoice_count": len(invoice_ids), "reference": result.reference},
    )
    return SuccessResponse(data=result, message="Bukti transfer terkirim")


@router.get("/payments/{submission_id}/receipt.pdf")
async def get_payment_receipt(
    submission_id: uuid.UUID, user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    pdf_bytes = await payments_service.receipt_authorized_for_family(db, submission_id, user)
    return StreamingResponse(
        iter([pdf_bytes]), media_type="application/pdf",
        headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'inline; filename="kuitansi.pdf"',
            "Content-Security-Policy": "sandbox",
        },
    )


@router.post("/payments/dispensation-request", response_model=SuccessResponse[None], status_code=201)
async def dispensation_request(
    body: DispensationRequestIn, request: Request, user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    await payments_service.request_dispensation(db, user, body.athlete_id, body.note)
    await _audit(db, request, user, "dispensation_request", body.athlete_id or user.id, {"has_note": bool(body.note)})
    return SuccessResponse(data=None, message="Admin akan menghubungi Anda.")


# ── Jadwal latihan (3.2), orang tua/atlet (kontrak jadwal-latihan.md) ───────

@router.get("/schedule", response_model=SuccessResponse[ScheduleOut])
async def schedule(
    date_from: date = Query(..., alias="from"), date_to: date = Query(..., alias="to"),
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    return SuccessResponse(data=await service.get_schedule(db, user, date_from, date_to), message="OK")


@router.post(
    "/athletes/{athlete_id}/sessions/{session_id}/confirm", response_model=SuccessResponse[ScheduleItemOut],
)
async def confirm_session(
    athlete_id: uuid.UUID, session_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    item = await service.confirm_attendance(db, user, athlete_id, session_id)
    await _audit(db, request, user, "confirm_attendance", session_id, {"athlete_id": str(athlete_id)})
    return SuccessResponse(data=item, message="Konfirmasi hadir disimpan")


@router.delete(
    "/athletes/{athlete_id}/sessions/{session_id}/confirm", response_model=SuccessResponse[ScheduleItemOut],
)
async def cancel_confirm_session(
    athlete_id: uuid.UUID, session_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    item = await service.cancel_confirm(db, user, athlete_id, session_id)
    await _audit(db, request, user, "cancel_confirm_attendance", session_id, {"athlete_id": str(athlete_id)})
    return SuccessResponse(data=item, message="Konfirmasi hadir dibatalkan")


@router.post("/athletes/{athlete_id}/sessions/{session_id}/izin", response_model=SuccessResponse[ScheduleItemOut])
async def izin_session(
    athlete_id: uuid.UUID, session_id: uuid.UUID, body: IzinIn, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    item = await service.submit_izin(db, user, athlete_id, session_id, body.reason, body.note)
    await _audit(
        db, request, user, "submit_izin", session_id,
        {"athlete_id": str(athlete_id), "reason": body.reason, "has_note": bool(body.note)},
    )
    return SuccessResponse(data=item, message="Izin terkirim")


@router.delete("/athletes/{athlete_id}/sessions/{session_id}/izin", response_model=SuccessResponse[ScheduleItemOut])
async def cancel_izin_session(
    athlete_id: uuid.UUID, session_id: uuid.UUID, request: Request,
    user: User = Depends(_me), db: AsyncSession = Depends(get_db),
):
    item = await service.cancel_izin(db, user, athlete_id, session_id)
    await _audit(db, request, user, "cancel_izin", session_id, {"athlete_id": str(athlete_id)})
    return SuccessResponse(data=item, message="Izin dibatalkan")


@router.get("/athletes/{athlete_id}/attendance", response_model=SuccessResponse[AttendanceOut])
async def attendance(athlete_id: uuid.UUID, user: User = Depends(_me), db: AsyncSession = Depends(get_db)):
    return SuccessResponse(data=await service.get_attendance(db, user, athlete_id), message="OK")
