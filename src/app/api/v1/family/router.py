"""/api/v1/family — Profil anak, Tahap 1 (desain v6, papan 3.8 / 3.8b).

A parent's own view of each child's profile. Authentication mirrors
registration/router.py's `_me`: the signed-in registrant account, not a
permission — ownership is decided by `service._own_athlete`.
"""
import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.api.v1.family import service
from app.api.v1.registration.router import _me
from app.core.audit import audit_after_commit
from app.models.user import User
from app.schemas.common import SuccessResponse
from app.schemas.family import (
    AthleteDetailOut,
    AthleteSummaryOut,
    ConsentIn,
    ContactIn,
    ContactOut,
    InjuryIn,
    InjuryOut,
)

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
    contact = await service.update_contact(db, user, athlete_id, contact_id, body)
    await _audit(db, request, user, "update_contact", contact.id, {"fields": list(ContactIn.model_fields.keys())})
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
