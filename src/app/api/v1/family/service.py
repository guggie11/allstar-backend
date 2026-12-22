"""Profil anak, Tahap 1 (desain v6, papan 3.8 / 3.8b): service layer.

Ownership goes through one helper, `_own_athlete`: an account only ever sees
its own, already-sent athletes. Tahap 2 will swap this single helper for the
father/mother family check — nothing else here should duplicate the check.
"""
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.registration.service import (
    age_on,
    club_today,
    family_root_id,
    get_profile,
    registrant_role,
)
from app.core import storage
from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.core.security import hash_password, sha256_hex, verify_password
from app.models.family import (
    MAX_CONTACTS_PER_ATHLETE,
    AthleteContact,
    AthleteFile,
    AthleteInjury,
    AthleteProfile,
    FamilyInvitation,
)
from app.models.notification import Notification
from app.models.rbac import Role, UserRole
from app.models.registration import Athlete, RegistrantProfile, RegistrationConsent
from app.models.user import User
from app.schemas.family import (
    SECTION_SCHEMAS,
    AccountHolderOut,
    AthleteCoverOut,
    AthleteDetailOut,
    AthleteSummaryOut,
    ConsentIn,
    ConsentItem,
    ConsentsOut,
    ContactIn,
    ContactOut,
    DocumentFileOut,
    DocumentOut,
    FamilyInvitationOut,
    FamilyMembersOut,
    GearOut,
    GeneralOut,
    HealthOut,
    InjuryIn,
    InjuryOut,
    InvitationChildBrief,
    InvitationLookupOut,
    PhotoOut,
    ProgramRef,
    SchoolOut,
)

#: Document slots, in the order the contract's GET /family/athletes/{id} wants
#: them (contract §API). "status" is always computed, never stored directly.
_DOCUMENT_DEFS = [
    {"key": "birth_cert", "label": "Akta kelahiran", "required": True},
    {"key": "school_card", "label": "Kartu pelajar / rapor", "required": False},
    {"key": "health_letter", "label": "Surat keterangan sehat", "required": True},
    {"key": "pas_photo", "label": "Pas foto", "required": False},
]
_DOCUMENT_KEYS = {d["key"] for d in _DOCUMENT_DEFS}
#: A health_letter's valid_until may not reach further than this into the future.
_VALID_UNTIL_MAX_FUTURE = timedelta(days=365 * 3)
#: contract: "expiring = valid_until within 30 days (WIB club_today)".
_EXPIRING_WINDOW = timedelta(days=30)
#: contract D4: gallery max 20 photos per child.
GALLERY_MAX_PHOTOS = 20


def _not_found() -> AppException:
    return AppException("ATHLETE_NOT_FOUND", "Data anak tidak ditemukan", 404)


async def _own_athlete(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> Athlete:
    """The single ownership check (contract §Backend): the caller's own, non-draft athlete.

    "Own" goes through `family_root_id`: a second linked parent owns exactly
    what the family's owner account owns (Keluarga & akses, Tahap 2).
    """
    root = await family_root_id(db, user.id)
    athlete = await db.get(Athlete, athlete_id)
    if athlete is None or athlete.account_id != root or athlete.status == "draft":
        raise _not_found()
    return athlete


async def _own_athlete_for_update(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> Athlete:
    """Same check as `_own_athlete`, but with the row locked until commit.

    Used where a concurrent write on the SAME athlete must serialize (the
    6-contact cap in `add_contact`): without the lock, two requests can both
    count 5 existing contacts, both decide there is room, and both insert a
    7th before either commits.
    """
    root = await family_root_id(db, user.id)
    athlete = (
        await db.execute(select(Athlete).where(Athlete.id == athlete_id).with_for_update())
    ).scalar_one_or_none()
    if athlete is None or athlete.account_id != root or athlete.status == "draft":
        raise _not_found()
    return athlete


def initials(name: str) -> str:
    words = name.split()
    return "".join(w[0] for w in words[:2]).upper() or "?"


def first_name(name: str) -> str:
    return name.split()[0] if name.split() else name


async def _get_or_create_profile(db: AsyncSession, athlete_id: uuid.UUID) -> AthleteProfile:
    profile = await db.get(AthleteProfile, athlete_id)
    if profile is None:
        profile = AthleteProfile(athlete_id=athlete_id)
        db.add(profile)
        await db.flush()
    return profile


def _updated_by_role(updated_by: uuid.UUID | None, family_ids: set[uuid.UUID]) -> str | None:
    if updated_by is None:
        return None
    return "parent" if updated_by in family_ids else "admin"


def _summary(a: Athlete, today: date, cover_photo_id: uuid.UUID | None = None) -> AthleteSummaryOut:
    return AthleteSummaryOut(
        id=a.id, is_self=a.is_self, name=a.name, first_name=first_name(a.name), initials=initials(a.name),
        reg_no=a.reg_no, status=a.status, program=ProgramRef(id=a.program_id, name=a.program.name if a.program else ""),
        submitted_at=a.submitted_at, age=age_on(a.birth_date, today), cover_photo_id=cover_photo_id,
    )


async def _family_athletes_ordered(db: AsyncSession, root: uuid.UUID) -> list[Athlete]:
    """The family's sent athletes, in the one order every child-name listing uses.

    GET /family/athletes (`list_family_athletes`) orders by `created_at,
    name` — this is that same query, factored out so the invitation email,
    the public lookup, and the "undangan diterima" notification can never
    drift into their own order again (they each used to run their own copy).
    """
    return list(
        (
            await db.execute(
                select(Athlete).where(Athlete.account_id == root, Athlete.status != "draft")
                .order_by(Athlete.created_at, Athlete.name)
            )
        ).scalars().all()
    )


async def _cover_ids(db: AsyncSession, athlete_ids: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """athlete_id -> cover photo id, for every athlete that has one (batched,
    so list_family_athletes doesn't run one query per child)."""
    if not athlete_ids:
        return {}
    rows = (
        await db.execute(
            select(AthleteFile.athlete_id, AthleteFile.id).where(
                AthleteFile.athlete_id.in_(athlete_ids), AthleteFile.kind == "gallery", AthleteFile.is_cover.is_(True),
            )
        )
    ).all()
    return dict(rows)


async def list_family_athletes(db: AsyncSession, user: User) -> list[AthleteSummaryOut]:
    root = await family_root_id(db, user.id)
    rows = await _family_athletes_ordered(db, root)
    today = club_today()
    covers = await _cover_ids(db, [a.id for a in rows])
    return [_summary(a, today, covers.get(a.id)) for a in rows]


async def _consents_out(db: AsyncSession, athlete: Athlete) -> ConsentsOut:
    """Riwayat per kind; nilai terbaru menang (contract §Backend Izin).

    Ordered by `given_at` desc, then `seq` desc (both model.py:RegistrationConsent
    docstring) — two rows written in the very same request (submit()'s four
    consents) or by two requests landing in the same tick still have a real,
    stable order instead of whichever the database happens to return first.
    """
    rows = (
        await db.execute(
            select(RegistrationConsent).where(RegistrationConsent.athlete_id == athlete.id)
            .order_by(RegistrationConsent.given_at.desc(), RegistrationConsent.seq.desc())
        )
    ).scalars().all()
    latest: dict[str, RegistrationConsent] = {}
    for row in rows:
        latest.setdefault(row.kind, row)  # first seen per kind = latest (already ordered desc)
    items = {}
    for kind in ("media", "internal", "external_race", "ai"):
        row = latest.get(kind)
        if row is not None:
            items[kind] = ConsentItem(granted=row.granted, updated_at=row.given_at)
        elif kind == "media":
            items[kind] = ConsentItem(granted=athlete.media_consent, updated_at=None)
        else:
            items[kind] = ConsentItem(granted=False, updated_at=None)
    return ConsentsOut(**items)


async def _family_member_ids(db: AsyncSession, root: uuid.UUID) -> set[uuid.UUID]:
    """Every account id belonging to this family (contract: both parents are 'parent')."""
    linked = (
        await db.execute(select(RegistrantProfile.user_id).where(RegistrantProfile.family_owner_id == root))
    ).scalars().all()
    return {root, *linked}


async def get_athlete_detail(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> AthleteDetailOut:
    athlete = await _own_athlete(db, user, athlete_id)
    profile = await _get_or_create_profile(db, athlete_id)
    account_profile = await db.get(RegistrantProfile, athlete.account_id)
    account_user = await db.get(User, athlete.account_id)
    family_ids = await _family_member_ids(db, athlete.account_id)

    contacts = (
        await db.execute(
            select(AthleteContact).where(AthleteContact.athlete_id == athlete_id)
            .order_by(AthleteContact.emergency_order.is_(None), AthleteContact.created_at)
        )
    ).scalars().all()
    injuries = (
        await db.execute(
            select(AthleteInjury).where(AthleteInjury.athlete_id == athlete_id)
            .order_by(AthleteInjury.created_at.desc())
        )
    ).scalars().all()

    today = club_today()
    role = _updated_by_role
    general = GeneralOut(
        nickname=profile.nickname, birth_place=profile.birth_place, address=profile.address,
        dominant_hand=profile.dominant_hand, updated_at=profile.general_updated_at,
        updated_by_role=role(profile.general_updated_by, family_ids),
    )
    school = None
    if not athlete.is_self:
        school = SchoolOut(
            school_name=profile.school_name, school_grade=profile.school_grade,
            school_pickup=profile.school_pickup, school_note=profile.school_note,
            updated_at=profile.school_updated_at,
            updated_by_role=role(profile.school_updated_by, family_ids),
        )
    health = HealthOut(
        blood_type=profile.blood_type, medication_carried=profile.medication_carried,
        routine_medication=profile.routine_medication, doctor=profile.doctor, insurance=profile.insurance,
        coach_message=profile.coach_message, allergy=athlete.allergy, health_condition=athlete.health_condition,
        height_cm=None, weight_kg=None, updated_at=profile.health_updated_at,
        updated_by_role=role(profile.health_updated_by, family_ids),
    )
    gear = GearOut(
        shoe=profile.shoe, helmet=profile.helmet, protector=profile.protector, jersey=profile.jersey,
        registration_gear=athlete.gear, updated_at=profile.gear_updated_at,
        updated_by_role=role(profile.gear_updated_by, family_ids),
    )

    cover_id = (
        await db.execute(
            select(AthleteFile.id).where(
                AthleteFile.athlete_id == athlete_id, AthleteFile.kind == "gallery", AthleteFile.is_cover.is_(True),
            )
        )
    ).scalar_one_or_none()
    photo_count = len(
        (
            await db.execute(
                select(AthleteFile.id).where(AthleteFile.athlete_id == athlete_id, AthleteFile.kind == "gallery")
            )
        ).all()
    )

    return AthleteDetailOut(
        **_summary(athlete, today, cover_id).model_dump(),
        sex=athlete.sex, birth_date=athlete.birth_date,
        general=general, school=school, health=health, gear=gear,
        account_holder=AccountHolderOut(
            name=account_user.name if account_user else "",
            relation=account_profile.relation if account_profile else None,
            phone=account_profile.phone if account_profile else "",
            email=account_user.email if account_user else "",
            is_emergency_contact=athlete.emergency_same_as_account,
        ),
        contacts=[
            ContactOut(
                id=c.id, name=c.name, relation=c.relation, phone=c.phone, can_pickup=c.can_pickup,
                emergency_order=c.emergency_order, note=c.note, created_at=c.created_at, updated_at=c.updated_at,
            )
            for c in contacts
        ],
        injuries=[
            InjuryOut(
                id=i.id, occurred_on=i.occurred_on, what=i.what, care=i.care, source=i.source, status=i.status,
                created_at=i.created_at,
            )
            for i in injuries
        ],
        consents=await _consents_out(db, athlete),
        documents=await _documents_out(db, athlete_id),
        cover=AthleteCoverOut(id=cover_id) if cover_id is not None else None,
        photo_count=photo_count,
    )


# ── Sections ─────────────────────────────────────────────────────────────────

_SECTION_FIELDS = {
    "general": ("nickname", "birth_place", "address", "dominant_hand"),
    "school": ("school_name", "school_grade", "school_pickup", "school_note"),
    "health": ("blood_type", "medication_carried", "routine_medication", "doctor", "insurance", "coach_message"),
    "gear": ("shoe", "helmet", "protector", "jersey"),
}


async def update_section(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, section: str, raw_body: dict,
) -> tuple[AthleteDetailOut, list[str]]:
    if section not in SECTION_SCHEMAS:
        raise AppException("SECTION_INVALID", "Bagian tidak dikenali.", 404)
    athlete = await _own_athlete(db, user, athlete_id)
    if section == "school" and athlete.is_self:
        raise _not_found()

    try:
        body = SECTION_SCHEMAS[section](**raw_body)
    except Exception as err:  # pydantic.ValidationError
        raise AppException("VALIDATION_ERROR", "Periksa kembali data yang diisi.", 422) from err

    profile = await _get_or_create_profile(db, athlete_id)
    fields = list(_SECTION_FIELDS[section]) + (["allergy", "health_condition"] if section == "health" else [])

    def _snapshot() -> dict:
        snap = {f: getattr(profile, f) for f in _SECTION_FIELDS[section]}
        if section == "health":
            snap["allergy"], snap["health_condition"] = athlete.allergy, athlete.health_condition
        return snap

    before = _snapshot()
    now = datetime.now(UTC).replace(tzinfo=None)
    for field in _SECTION_FIELDS[section]:
        setattr(profile, field, getattr(body, field))
    if section == "health":
        athlete.allergy = body.allergy
        athlete.health_condition = body.health_condition
    setattr(profile, f"{section}_updated_at", now)
    setattr(profile, f"{section}_updated_by", user.id)
    after = _snapshot()
    changed = [f for f in fields if before[f] != after[f]]

    await db.commit()
    return await get_athlete_detail(db, user, athlete_id), changed


# ── Contacts ─────────────────────────────────────────────────────────────────

async def _check_order_conflict(
    db: AsyncSession, athlete: Athlete, order: int | None, exclude_id: uuid.UUID | None = None,
) -> None:
    if order is None:
        return
    # Contact 1 is the account holder whenever emergency_same_as_account is
    # true (account_holder.is_emergency_contact) — no athlete_contacts row
    # backs that slot, so the usual "already taken" select would miss it.
    if order == 1 and athlete.emergency_same_as_account:
        raise AppException("CONTACT_ORDER_TAKEN", "Urutan kontak darurat ini sudah dipakai.", 409)
    stmt = select(AthleteContact.id).where(
        AthleteContact.athlete_id == athlete.id, AthleteContact.emergency_order == order,
    )
    if exclude_id is not None:
        stmt = stmt.where(AthleteContact.id != exclude_id)
    if (await db.execute(stmt)).first() is not None:
        raise AppException("CONTACT_ORDER_TAKEN", "Urutan kontak darurat ini sudah dipakai.", 409)


async def _contact_count(db: AsyncSession, athlete_id: uuid.UUID) -> int:
    """A named step (like registration/service.py's `_booked_counts`) so a
    concurrency test can widen the race window around it specifically.
    """
    rows = await db.execute(select(AthleteContact.id).where(AthleteContact.athlete_id == athlete_id))
    return len(rows.all())


async def add_contact(db: AsyncSession, user: User, athlete_id: uuid.UUID, body: ContactIn) -> AthleteContact:
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    if await _contact_count(db, athlete.id) >= MAX_CONTACTS_PER_ATHLETE:
        raise AppException("CONTACT_LIMIT", f"Maksimal {MAX_CONTACTS_PER_ATHLETE} kontak per anak.", 422)
    await _check_order_conflict(db, athlete, body.emergency_order)
    contact = AthleteContact(
        id=uuid.uuid4(), athlete_id=athlete.id, name=body.name, relation=body.relation, phone=body.phone,
        can_pickup=body.can_pickup, emergency_order=body.emergency_order, note=body.note,
    )
    try:
        # The pre-check above has a race window (two requests both pass it
        # before either inserts); uq_athlete_contacts_emergency_order is the
        # real guarantee. The loser rolls back only its SAVEPOINT, not the
        # whole transaction, and gets the same 409 as the pre-check would.
        async with db.begin_nested():
            db.add(contact)
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise AppException("CONTACT_ORDER_TAKEN", "Urutan kontak darurat ini sudah dipakai.", 409) from None
    await db.commit()
    await db.refresh(contact)
    return contact


async def _own_contact(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, contact_id: uuid.UUID,
) -> tuple[Athlete, AthleteContact]:
    athlete = await _own_athlete(db, user, athlete_id)
    contact = await db.get(AthleteContact, contact_id)
    if contact is None or contact.athlete_id != athlete_id:
        raise AppException("CONTACT_NOT_FOUND", "Kontak tidak ditemukan.", 404)
    return athlete, contact


#: Fields update_contact may change — also what its audit diffs (point 2, review).
_CONTACT_FIELDS = ("name", "relation", "phone", "can_pickup", "emergency_order", "note")


async def update_contact(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, contact_id: uuid.UUID, body: ContactIn,
) -> tuple[AthleteContact, list[str]]:
    athlete, contact = await _own_contact(db, user, athlete_id, contact_id)
    await _check_order_conflict(db, athlete, body.emergency_order, exclude_id=contact.id)
    before = {f: getattr(contact, f) for f in _CONTACT_FIELDS}
    try:
        async with db.begin_nested():
            contact.name, contact.relation, contact.phone = body.name, body.relation, body.phone
            contact.can_pickup = body.can_pickup
            contact.emergency_order, contact.note = body.emergency_order, body.note
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise AppException("CONTACT_ORDER_TAKEN", "Urutan kontak darurat ini sudah dipakai.", 409) from None
    after = {f: getattr(contact, f) for f in _CONTACT_FIELDS}
    changed = [f for f in _CONTACT_FIELDS if before[f] != after[f]]
    await db.commit()
    await db.refresh(contact)
    return contact, changed


async def delete_contact(db: AsyncSession, user: User, athlete_id: uuid.UUID, contact_id: uuid.UUID) -> None:
    _, contact = await _own_contact(db, user, athlete_id, contact_id)
    await db.delete(contact)
    await db.commit()


# ── Injuries ─────────────────────────────────────────────────────────────────

#: Indonesian month abbreviations for the Head Coach notification (contract).
_MONTHS_ID = (
    "Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des",
)


def _id_date(d: date) -> str:
    return f"{d.day} {_MONTHS_ID[d.month - 1]} {d.year}"


async def _notify_head_coaches(
    db: AsyncSession, athlete_name: str, occurred_on: date, what: str, reporter_name: str, reporter_relation: str | None,
) -> None:
    rows = (
        await db.execute(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(Role.name == "Head Coach", User.status == "active", User.deleted_at.is_(None))
        )
    ).scalars().all()
    reporter = f"{reporter_name} ({reporter_relation})" if reporter_relation else reporter_name
    message = f"{_id_date(occurred_on)} · {what}. Dilaporkan {reporter}."
    for hc in rows:
        db.add(Notification(
            id=uuid.uuid4(), user_id=hc.id, title=f"Laporan cedera: {athlete_name}",
            message=message, type="info", link=None,
        ))


async def add_injury(db: AsyncSession, user: User, athlete_id: uuid.UUID, body: InjuryIn) -> AthleteInjury:
    athlete = await _own_athlete(db, user, athlete_id)
    today = club_today()
    if body.occurred_on > today:
        raise AppException("INJURY_DATE_FUTURE", "Tanggal cedera tidak boleh di masa depan.", 422)
    if body.occurred_on < athlete.birth_date:
        raise AppException("INJURY_DATE_BEFORE_BIRTH", "Tanggal cedera sebelum tanggal lahir.", 422)
    injury = AthleteInjury(
        id=uuid.uuid4(), athlete_id=athlete.id, occurred_on=body.occurred_on, what=body.what, care=body.care,
        source="parent", status="waiting", reported_by=user.id,
    )
    db.add(injury)
    account_profile = await db.get(RegistrantProfile, user.id)
    await _notify_head_coaches(
        db, athlete.name, body.occurred_on, body.what, user.name,
        account_profile.relation if account_profile else None,
    )
    await db.commit()
    await db.refresh(injury)
    return injury


# ── Consents ─────────────────────────────────────────────────────────────────

async def set_consent(db: AsyncSession, user: User, athlete_id: uuid.UUID, body: ConsentIn) -> None:
    from app.core.config import settings

    athlete = await _own_athlete(db, user, athlete_id)
    now = datetime.now(UTC).replace(tzinfo=None)
    db.add(RegistrationConsent(
        id=uuid.uuid4(), athlete_id=athlete.id, kind=body.kind, granted=body.granted,
        terms_version=settings.REGISTRATION_TERMS_VERSION, given_by=user.id, given_at=now,
    ))
    if body.kind == "media":
        athlete.media_consent = body.granted
    await db.commit()


# ── Dokumen & Galeri foto, Tahap 3 (desain v6, papan 3.x Profil anak) ───────

def _document_not_found() -> AppException:
    return AppException("DOCUMENT_NOT_FOUND", "Dokumen tidak ditemukan.", 404)


def _photo_not_found() -> AppException:
    return AppException("PHOTO_NOT_FOUND", "Foto tidak ditemukan.", 404)


def _photo_limit() -> AppException:
    return AppException("PHOTO_LIMIT", "Maksimal 20 foto per anak. Hapus foto lama dulu.", 409)


def document_label(key: str) -> str:
    return next(d["label"] for d in _DOCUMENT_DEFS if d["key"] == key)


def _document_status(key: str, file: AthleteFile | None, today: date) -> str:
    """contract §API: expiring/expired only ever apply to health_letter;
    every other kind is just missing or uploaded.
    """
    if file is None:
        return "missing"
    if key != "health_letter" or file.valid_until is None:
        return "uploaded"
    if file.valid_until < today:
        return "expired"
    if file.valid_until - today <= _EXPIRING_WINDOW:
        return "expiring"
    return "uploaded"


def document_out(file: AthleteFile, key: str) -> DocumentOut:
    d = next(d for d in _DOCUMENT_DEFS if d["key"] == key)
    return DocumentOut(
        key=key, label=d["label"], required=d["required"], status=_document_status(key, file, club_today()),
        file=DocumentFileOut(
            id=file.id, content_type=file.content_type, uploaded_at=file.created_at,
            valid_until=file.valid_until, is_pdf=file.content_type == "application/pdf",
        ),
    )


async def _get_document(db: AsyncSession, athlete_id: uuid.UUID, key: str) -> AthleteFile | None:
    return (
        await db.execute(select(AthleteFile).where(AthleteFile.athlete_id == athlete_id, AthleteFile.kind == key))
    ).scalar_one_or_none()


async def _documents_out(db: AsyncSession, athlete_id: uuid.UUID) -> list[DocumentOut]:
    rows = (
        await db.execute(
            select(AthleteFile).where(AthleteFile.athlete_id == athlete_id, AthleteFile.kind.in_(_DOCUMENT_KEYS))
        )
    ).scalars().all()
    by_kind = {r.kind: r for r in rows}
    today = club_today()
    out = []
    for d in _DOCUMENT_DEFS:
        file = by_kind.get(d["key"])
        file_out = None
        if file is not None:
            file_out = DocumentFileOut(
                id=file.id, content_type=file.content_type, uploaded_at=file.created_at,
                valid_until=file.valid_until, is_pdf=file.content_type == "application/pdf",
            )
        out.append(DocumentOut(
            key=d["key"], label=d["label"], required=d["required"],
            status=_document_status(d["key"], file, today), file=file_out,
        ))
    return out


@dataclass
class DocumentUploadResult:
    file: AthleteFile
    replaced: bool


async def upload_document(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, key: str, upload, valid_until: date | None,
) -> DocumentUploadResult:
    """Validate, process and store one document (contract §API PUT
    .../documents/{key}): write the file first, THEN insert the row — if the
    DB step fails, the just-written file is removed again (never the other
    way around, which would leave a row pointing at nothing).
    """
    if key not in _DOCUMENT_KEYS:
        raise _document_not_found()
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    today = club_today()
    if key == "health_letter":
        if valid_until is None:
            raise AppException("VALID_UNTIL_REQUIRED", "Isi tanggal berlaku surat.", 422)
        if valid_until > today + _VALID_UNTIL_MAX_FUTURE:
            raise AppException("VALID_UNTIL_TOO_FAR", "Tanggal berlaku maksimal 3 tahun dari sekarang.", 422)
    else:
        valid_until = None

    raw = await storage.read_upload_capped(upload)
    file_id = uuid.uuid4()
    if storage.is_pdf(raw):
        storage.save_pdf_file(athlete.id, file_id, raw)
        content_type, ext, width, height, has_thumb = "application/pdf", "pdf", None, None, False
    else:
        processed = storage.detect_and_process_image(raw)
        storage.save_image_files(athlete.id, file_id, processed)
        content_type, ext = "image/jpeg", "jpg"
        width, height, has_thumb = processed.width, processed.height, True

    existing = await _get_document(db, athlete.id, key)
    new_row = AthleteFile(
        id=file_id, athlete_id=athlete.id, kind=key, content_type=content_type, ext=ext,
        size_bytes=len(raw), width=width, height=height, has_thumb=has_thumb,
        valid_until=valid_until, is_cover=False, uploaded_by=user.id,
    )
    try:
        if existing is not None:
            await db.delete(existing)
            await db.flush()
        db.add(new_row)
        await db.commit()
    except Exception:
        await db.rollback()
        storage.remove_file(athlete.id, file_id, ext, has_thumb)
        raise
    await db.refresh(new_row)

    if existing is not None:
        storage.remove_file(athlete.id, existing.id, existing.ext, existing.has_thumb)
    return DocumentUploadResult(file=new_row, replaced=existing is not None)


async def delete_document(db: AsyncSession, user: User, athlete_id: uuid.UUID, key: str) -> AthleteFile:
    if key not in _DOCUMENT_KEYS:
        raise _document_not_found()
    athlete = await _own_athlete(db, user, athlete_id)
    existing = await _get_document(db, athlete.id, key)
    if existing is None:
        raise _document_not_found()
    await db.delete(existing)
    await db.commit()
    storage.remove_file(athlete.id, existing.id, existing.ext, existing.has_thumb)
    return existing


async def get_document_file(db: AsyncSession, user: User, athlete_id: uuid.UUID, key: str):
    if key not in _DOCUMENT_KEYS:
        raise _document_not_found()
    athlete = await _own_athlete(db, user, athlete_id)
    file = await _get_document(db, athlete.id, key)
    if file is None:
        raise _document_not_found()
    return file, storage.file_path(athlete.id, file.id, file.ext)


def photo_out(file: AthleteFile) -> PhotoOut:
    return PhotoOut(id=file.id, uploaded_at=file.created_at, is_cover=file.is_cover, width=file.width, height=file.height)


async def _gallery_count(db: AsyncSession, athlete_id: uuid.UUID) -> int:
    rows = await db.execute(select(AthleteFile.id).where(AthleteFile.athlete_id == athlete_id, AthleteFile.kind == "gallery"))
    return len(rows.all())


async def list_photos(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> list[AthleteFile]:
    athlete = await _own_athlete(db, user, athlete_id)
    return list(
        (
            await db.execute(
                select(AthleteFile).where(AthleteFile.athlete_id == athlete.id, AthleteFile.kind == "gallery")
                .order_by(AthleteFile.created_at.desc())
            )
        ).scalars().all()
    )


async def add_photo(db: AsyncSession, user: User, athlete_id: uuid.UUID, upload) -> AthleteFile:
    """The athlete row is locked for the whole check-then-insert (contract:
    '21st -> 409 PHOTO_LIMIT, count under the athlete FOR UPDATE lock') —
    the same shape as add_contact's 6-contact cap.
    """
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    count = await _gallery_count(db, athlete.id)
    if count >= GALLERY_MAX_PHOTOS:
        raise _photo_limit()

    raw = await storage.read_upload_capped(upload)
    processed = storage.detect_and_process_image(raw)
    file_id = uuid.uuid4()
    storage.save_image_files(athlete.id, file_id, processed)
    row = AthleteFile(
        id=file_id, athlete_id=athlete.id, kind="gallery", content_type="image/jpeg", ext="jpg",
        size_bytes=len(raw), width=processed.width, height=processed.height, has_thumb=True,
        valid_until=None, is_cover=(count == 0), uploaded_by=user.id,
    )
    try:
        db.add(row)
        await db.commit()
    except Exception:
        await db.rollback()
        storage.remove_file(athlete.id, file_id, "jpg", True)
        raise
    await db.refresh(row)
    return row


async def _own_photo(db: AsyncSession, athlete_id: uuid.UUID, photo_id: uuid.UUID) -> AthleteFile:
    photo = await db.get(AthleteFile, photo_id)
    if photo is None or photo.athlete_id != athlete_id or photo.kind != "gallery":
        raise _photo_not_found()
    return photo


async def set_cover(db: AsyncSession, user: User, athlete_id: uuid.UUID, photo_id: uuid.UUID) -> AthleteFile:
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    photo = await _own_photo(db, athlete.id, photo_id)
    if not photo.is_cover:
        await db.execute(
            update(AthleteFile)
            .where(AthleteFile.athlete_id == athlete.id, AthleteFile.kind == "gallery", AthleteFile.is_cover.is_(True))
            .values(is_cover=False)
        )
        photo.is_cover = True
    await db.commit()
    await db.refresh(photo)
    return photo


async def delete_photo(db: AsyncSession, user: User, athlete_id: uuid.UUID, photo_id: uuid.UUID) -> AthleteFile:
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    photo = await _own_photo(db, athlete.id, photo_id)
    was_cover = photo.is_cover
    await db.delete(photo)
    await db.flush()
    if was_cover:
        newest = (
            await db.execute(
                select(AthleteFile).where(AthleteFile.athlete_id == athlete.id, AthleteFile.kind == "gallery")
                .order_by(AthleteFile.created_at.desc())
            )
        ).scalars().first()
        if newest is not None:
            newest.is_cover = True
    await db.commit()
    storage.remove_file(athlete.id, photo.id, photo.ext, photo.has_thumb)
    return photo


async def get_photo_file(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, photo_id: uuid.UUID, size: str,
):
    athlete = await _own_athlete(db, user, athlete_id)
    photo = await _own_photo(db, athlete.id, photo_id)
    if size == "thumb" and photo.has_thumb:
        return photo, storage.thumb_path(athlete.id, photo.id)
    return photo, storage.file_path(athlete.id, photo.id, photo.ext)


# ── Keluarga & akses, Tahap 2 (desain v6, papan 3.8/3.8b, 2.3) ──────────────

INVITATION_TTL_DAYS = 7
_OPPOSITE_RELATION = {"Ayah": "Ibu", "Ibu": "Ayah"}
_GENERIC_EMAIL_CONFLICT = (
    "Email ini sudah dipakai akun lain. Minta orang tua tersebut mendaftar dengan "
    "email lain atau hubungi admin."
)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _invitation_not_found() -> AppException:
    return AppException("INVITATION_NOT_FOUND", "Undangan tidak ditemukan", 404)


async def _linked_profiles(db: AsyncSession, root: uuid.UUID) -> list[RegistrantProfile]:
    return list(
        (
            await db.execute(select(RegistrantProfile).where(RegistrantProfile.family_owner_id == root))
        ).scalars().all()
    )


async def family_children_first_names(db: AsyncSession, root: uuid.UUID) -> list[str]:
    """First names of the family's sent athletes, for the invitation email."""
    rows = await _family_athletes_ordered(db, root)
    return [first_name(a.name) for a in rows]


async def _active_invitation(db: AsyncSession, root: uuid.UUID) -> FamilyInvitation | None:
    """The family's current pending invitation, or None once it is expired."""
    inv = (
        await db.execute(
            select(FamilyInvitation).where(FamilyInvitation.owner_id == root, FamilyInvitation.status == "pending")
        )
    ).scalar_one_or_none()
    if inv is not None and inv.expires_at < _now():
        return None
    return inv


def _invitation_out(inv: FamilyInvitation, inviter_name: str) -> FamilyInvitationOut:
    return FamilyInvitationOut(
        id=inv.id, email=inv.email, relation=inv.relation, status="pending",
        expires_at=inv.expires_at, invited_by_name=inviter_name,
    )


async def get_members(db: AsyncSession, user: User) -> FamilyMembersOut:
    root = await family_root_id(db, user.id)
    owner_user = await db.get(User, root)
    owner_profile = await db.get(RegistrantProfile, root)
    linked = await _linked_profiles(db, root)

    members = [{
        "user_id": root, "name": owner_user.name, "relation": owner_profile.relation if owner_profile else None,
        "email": owner_user.email, "phone": owner_profile.phone if owner_profile else "",
        "is_owner": True, "is_me": root == user.id,
    }]
    for profile in linked:
        linked_user = await db.get(User, profile.user_id)
        if linked_user is None:
            continue
        members.append({
            "user_id": profile.user_id, "name": linked_user.name, "relation": profile.relation,
            "email": linked_user.email, "phone": profile.phone, "is_owner": False,
            "is_me": profile.user_id == user.id,
        })

    invitation = await _active_invitation(db, root)
    invitation_out = None
    if invitation is not None:
        inviter = await db.get(User, invitation.invited_by) if invitation.invited_by else None
        invitation_out = _invitation_out(invitation, inviter.name if inviter else "")

    caller_profile = await db.get(RegistrantProfile, user.id)
    caller_relation = caller_profile.relation if caller_profile else None
    needs_relation = caller_relation is None
    invite_relation = _OPPOSITE_RELATION.get(caller_relation) if caller_relation else None
    can_invite = len(members) < 2 and invitation_out is None

    return FamilyMembersOut(
        members=members, invitation=invitation_out, can_invite=can_invite,
        invite_relation=invite_relation, needs_relation=needs_relation,
    )


async def create_invitation(db: AsyncSession, user: User, email: str) -> tuple[FamilyInvitation, str]:
    root = await family_root_id(db, user.id)
    caller_profile = await get_profile(db, user.id)
    if caller_profile.relation is None:
        raise AppException("RELATION_REQUIRED", "Pilih hubungan Ayah/Ibu Anda dengan anak dulu.", 422)

    owner_user = await db.get(User, root)
    linked = await _linked_profiles(db, root)
    if 1 + len(linked) >= 2:
        raise AppException("FAMILY_FULL", "Keluarga ini sudah punya dua akun orang tua.", 409)
    if await _active_invitation(db, root) is not None:
        raise AppException("INVITATION_EXISTS", "Sudah ada undangan yang sedang menunggu.", 409)

    member_emails = {owner_user.email.lower()}
    for profile in linked:
        linked_user = await db.get(User, profile.user_id)
        if linked_user:
            member_emails.add(linked_user.email.lower())
    if email in member_emails:
        raise AppException("EMAIL_IS_MEMBER", "Email ini sudah menjadi anggota keluarga ini.", 409)

    target = (await db.execute(select(User).where(func.lower(User.email) == email))).scalar_one_or_none()
    if target is not None:
        target_profile = await db.get(RegistrantProfile, target.id)
        if target_profile is None:
            # No registrant profile at all: a staff/coach/admin account.
            raise AppException("EMAIL_IS_STAFF", _GENERIC_EMAIL_CONFLICT, 409)
        has_children = (
            await db.execute(select(Athlete.id).where(Athlete.account_id == target.id))
        ).first() is not None
        if target_profile.family_owner_id is not None or has_children:
            raise AppException("EMAIL_TAKEN_OTHER_FAMILY", _GENERIC_EMAIL_CONFLICT, 409)

    relation = _OPPOSITE_RELATION[caller_profile.relation]
    raw_token = secrets.token_urlsafe(32)
    inv = FamilyInvitation(
        id=uuid.uuid4(), owner_id=root, invited_by=user.id, email=email, relation=relation,
        token_hash=sha256_hex(raw_token), status="pending", expires_at=_now() + timedelta(days=INVITATION_TTL_DAYS),
    )
    db.add(inv)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if not is_unique_violation(exc):
            raise
        raise AppException("INVITATION_EXISTS", "Sudah ada undangan yang sedang menunggu.", 409) from None
    await db.refresh(inv)
    return inv, raw_token


async def resend_invitation(db: AsyncSession, user: User, invitation_id: uuid.UUID) -> tuple[FamilyInvitation, str]:
    root = await family_root_id(db, user.id)
    inv = (
        await db.execute(select(FamilyInvitation).where(FamilyInvitation.id == invitation_id).with_for_update())
    ).scalar_one_or_none()
    if inv is None or inv.owner_id != root or inv.status != "pending":
        raise _invitation_not_found()
    raw_token = secrets.token_urlsafe(32)
    inv.token_hash = sha256_hex(raw_token)
    inv.expires_at = _now() + timedelta(days=INVITATION_TTL_DAYS)
    await db.commit()
    await db.refresh(inv)
    return inv, raw_token


async def cancel_invitation(db: AsyncSession, user: User, invitation_id: uuid.UUID) -> None:
    root = await family_root_id(db, user.id)
    inv = await db.get(FamilyInvitation, invitation_id)
    if inv is None or inv.owner_id != root or inv.status != "pending":
        raise _invitation_not_found()
    inv.status = "cancelled"
    await db.commit()


async def lookup_invitation(db: AsyncSession, token: str) -> InvitationLookupOut:
    """Public, unauthenticated: only what /terima-undangan needs to show (contract §API)."""
    token_hash = sha256_hex(token)
    inv = (
        await db.execute(select(FamilyInvitation).where(FamilyInvitation.token_hash == token_hash))
    ).scalar_one_or_none()
    if inv is None:
        return InvitationLookupOut(status="invalid")

    family_full = 1 + len(await _linked_profiles(db, inv.owner_id)) >= 2
    if inv.status != "pending" or inv.expires_at < _now() or family_full:
        return InvitationLookupOut(status="used")

    owner_user = await db.get(User, inv.owner_id)
    owner_profile = await db.get(RegistrantProfile, inv.owner_id)
    inviter = await db.get(User, inv.invited_by) if inv.invited_by else None
    children = await _family_athletes_ordered(db, inv.owner_id)
    child_items = [
        InvitationChildBrief(first_name=first_name(a.name), initials=initials(a.name), meta=a.program.name if a.program else "")
        for a in children
    ]
    return InvitationLookupOut(
        status="valid", inviter_name=(inviter or owner_user).name if (inviter or owner_user) else "",
        inviter_relation=owner_profile.relation if owner_profile else None,
        relation=inv.relation, email=inv.email, children=child_items,
    )


async def _lock_valid_invitation(db: AsyncSession, token: str) -> FamilyInvitation:
    """The row-level lock the contract's concurrency test exercises: two accepts of the

    same token at once serialize here, so only the first to commit succeeds — the
    second finds `status` already "accepted" and is refused, never a double link.
    """
    token_hash = sha256_hex(token)
    inv = (
        await db.execute(select(FamilyInvitation).where(FamilyInvitation.token_hash == token_hash).with_for_update())
    ).scalar_one_or_none()
    if inv is None:
        raise AppException("INVITATION_INVALID", "Undangan tidak berlaku.", 410)
    family_full = 1 + len(await _linked_profiles(db, inv.owner_id)) >= 2
    if inv.status != "pending" or inv.expires_at < _now() or family_full:
        raise AppException("INVITATION_INVALID", "Undangan tidak berlaku.", 410)
    return inv


async def _notify_inviter_accepted(db: AsyncSession, inv: FamilyInvitation, new_user: User) -> None:
    if inv.invited_by is None:
        return
    children = await _family_athletes_ordered(db, inv.owner_id)
    names = " & ".join(first_name(a.name) for a in children) if children else "anak Anda"
    db.add(Notification(
        id=uuid.uuid4(), user_id=inv.invited_by, title="Undangan diterima",
        message=f"{new_user.name} menerima undangan dan kini ikut memantau {names}.", type="info", link=None,
    ))


async def accept_new(db: AsyncSession, token: str, name: str, phone: str, password: str) -> User:
    inv = await _lock_valid_invitation(db, token)
    email = inv.email
    if (await db.execute(select(User.id).where(func.lower(User.email) == email))).first() is not None:
        raise AppException(
            "AUTH_EMAIL_ALREADY_EXISTS", "Email sudah terdaftar. Gunakan \"Masuk\" untuk menautkan akun ini.", 409
        )

    role = await registrant_role(db, "parent")
    user = User(
        id=uuid.uuid4(), name=name, email=email, password_hash=hash_password(password),
        status="active", is_verified=True,
    )
    db.add(user)
    await db.flush()
    db.add(RegistrantProfile(
        user_id=user.id, kind="parent", phone=phone, relation=inv.relation, family_owner_id=inv.owner_id,
    ))
    db.add(UserRole(user_id=user.id, role_id=role.id))
    inv.status = "accepted"
    inv.accepted_user_id = user.id
    await _notify_inviter_accepted(db, inv, user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise AppException("AUTH_EMAIL_ALREADY_EXISTS", "Email sudah terdaftar.", 409) from None
    await db.refresh(user)
    return user


async def accept_login(db: AsyncSession, token: str, email: str, password: str) -> User:
    inv = await _lock_valid_invitation(db, token)
    email = (email or "").strip().lower()
    if email != inv.email:
        raise AppException("EMAIL_MISMATCH", _GENERIC_EMAIL_CONFLICT, 409)

    user = (await db.execute(select(User).where(func.lower(User.email) == email))).scalar_one_or_none()
    if user is None or user.password_hash is None or not verify_password(password, user.password_hash):
        raise AppException("AUTH_INVALID_CREDENTIALS", "Email atau password salah", 401)

    profile = await db.get(RegistrantProfile, user.id)
    if profile is None:
        db.add(RegistrantProfile(
            user_id=user.id, kind="parent", phone="", relation=inv.relation, family_owner_id=inv.owner_id,
        ))
    else:
        has_children = (
            await db.execute(select(Athlete.id).where(Athlete.account_id == user.id))
        ).first() is not None
        if has_children or profile.family_owner_id is not None:
            raise AppException(
                "FAMILY_LINK_NOT_ALLOWED",
                "Akun ini sudah mendaftarkan anak sendiri atau tertaut ke keluarga lain. Hubungi admin.",
                409,
            )
        profile.relation = inv.relation
        profile.family_owner_id = inv.owner_id

    inv.status = "accepted"
    inv.accepted_user_id = user.id
    await _notify_inviter_accepted(db, inv, user)
    await db.commit()
    await db.refresh(user)
    return user
