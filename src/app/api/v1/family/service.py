"""Profil anak, Tahap 1 (desain v6, papan 3.8 / 3.8b): service layer.

Ownership goes through one helper, `_own_athlete`: an account only ever sees
its own, already-sent athletes. Tahap 2 will swap this single helper for the
father/mother family check — nothing else here should duplicate the check.
"""
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.registration.service import (
    age_on,
    club_now,
    club_today,
    family_root_id,
    get_profile,
    registrant_role,
)
from app.api.v1.sessions import service as sessions_service
from app.core import storage
from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.core.security import hash_password, sha256_hex, verify_password
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumMaterial
from app.models.family import (
    MAX_CONTACTS_PER_ATHLETE,
    MAX_RACE_TIME_MS,
    RACE_EVENTS,
    RACE_MEDALS,
    TIMED_RACE_EVENTS,
    AthleteContact,
    AthleteFile,
    AthleteInjury,
    AthleteMeasurement,
    AthleteProfile,
    AthleteRace,
    AthleteRaceResult,
    FamilyInvitation,
)
from app.models.notification import Notification
from app.models.plan import PlanItem
from app.models.rbac import Role, UserRole
from app.models.registration import Athlete, RegistrantProfile, RegistrationConsent
from app.models.session import SessionAttendance, TrainingSession
from app.models.user import User
from app.schemas.family import (
    SECTION_SCHEMAS,
    AccountHolderOut,
    AthleteCoverOut,
    AthleteDetailOut,
    AthleteSummaryOut,
    CardsOut,
    ConsentIn,
    ConsentItem,
    ConsentsOut,
    ContactIn,
    ContactOut,
    DeltasOut,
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
    MeasurementIn,
    MeasurementsPageOut,
    MeasurementUpdateIn,
    PbChartPointOut,
    PhotoOut,
    PointOut,
    ProgramRef,
    RaceFileOut,
    RaceMedalsOut,
    RaceOut,
    RacePbOut,
    RaceResultIn,
    RaceResultOut,
    RaceResultUpdateIn,
    RacesPageOut,
    RaceStatsOut,
    RaceUpdateIn,
    SchoolOut,
)
from app.schemas.schedule import (
    AttendanceMonthOut,
    AttendanceOut,
    AttendanceRecentOut,
    NextSessionOut,
    ScheduleAthleteOut,
    ScheduleItemOut,
    ScheduleOut,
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


async def family_member_ids(db: AsyncSession, root: uuid.UUID) -> set[uuid.UUID]:
    """Public wrapper around `_family_member_ids` for callers outside this
    module (kontrak kelola-iuran.md owner fix: finance notifications must
    reach "ayah dan ibu", not just the family owner account)."""
    return await _family_member_ids(db, root)


async def family_member_ids_map(db: AsyncSession, roots: list[uuid.UUID]) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Batched `family_member_ids`: one query for every root at once (owner
    fix: "no per-athlete N+1 for many athletes"), instead of calling
    `_family_member_ids` in a loop."""
    roots = list(dict.fromkeys(roots))
    if not roots:
        return {}
    linked = (
        await db.execute(
            select(RegistrantProfile.family_owner_id, RegistrantProfile.user_id)
            .where(RegistrantProfile.family_owner_id.in_(roots))
        )
    ).all()
    out: dict[uuid.UUID, set[uuid.UUID]] = {root: {root} for root in roots}
    for owner_id, user_id in linked:
        out[owner_id].add(user_id)
    return out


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


# Registrant/basic roles (seed.py SEED_ROLES): self-service registration and
# generic SSO legitimately create accounts with one of these — or no role at
# all — and no RegistrantProfile yet (contract D3 fix: lacking a profile is
# NOT by itself a staff signal). Anything else (super-admin, head-coach,
# coach, ...) is staff.
_REGISTRANT_ROLE_SLUGS = {"user", "parent", "athlete"}


async def _is_staff_account(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """True if the account holds any role outside the registrant/basic set."""
    slugs = (
        await db.execute(
            select(Role.slug).join(UserRole, UserRole.role_id == Role.id).where(UserRole.user_id == user_id)
        )
    ).scalars().all()
    return any(slug not in _REGISTRANT_ROLE_SLUGS for slug in slugs)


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
        if await _is_staff_account(db, target.id):
            raise AppException("EMAIL_IS_STAFF", _GENERIC_EMAIL_CONFLICT, 409)
        target_profile = await db.get(RegistrantProfile, target.id)
        has_children = (
            await db.execute(select(Athlete.id).where(Athlete.account_id == target.id))
        ).first() is not None
        if (target_profile is not None and target_profile.family_owner_id is not None) or has_children:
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


async def _lock_invitation_row(db: AsyncSession, *, token_hash: str | None = None, invitation_id: uuid.UUID | None = None) -> FamilyInvitation:
    stmt = select(FamilyInvitation).with_for_update()
    stmt = stmt.where(FamilyInvitation.id == invitation_id) if invitation_id is not None else stmt.where(
        FamilyInvitation.token_hash == token_hash
    )
    inv = (await db.execute(stmt)).scalar_one_or_none()
    if inv is None:
        raise AppException("INVITATION_INVALID", "Undangan tidak berlaku.", 410)
    family_full = 1 + len(await _linked_profiles(db, inv.owner_id)) >= 2
    if inv.status != "pending" or inv.expires_at < _now() or family_full:
        raise AppException("INVITATION_INVALID", "Undangan tidak berlaku.", 410)
    return inv


async def _lock_valid_invitation(db: AsyncSession, token: str) -> FamilyInvitation:
    """The row-level lock the contract's concurrency test exercises: two accepts of the

    same token at once serialize here, so only the first to commit succeeds — the
    second finds `status` already "accepted" and is refused, never a double link.
    """
    return await _lock_invitation_row(db, token_hash=sha256_hex(token))


async def validate_invitation_token(db: AsyncSession, token: str) -> uuid.UUID | None:
    """Read-only check used before sending the browser to Google (contract §Backend

    point 1): is this token usable right now? No lock is held past this request —
    the real, race-safe check happens again in accept_google via _lock_invitation_row.
    """
    token_hash = sha256_hex(token)
    inv = (await db.execute(select(FamilyInvitation).where(FamilyInvitation.token_hash == token_hash))).scalar_one_or_none()
    if inv is None:
        return None
    family_full = 1 + len(await _linked_profiles(db, inv.owner_id)) >= 2
    if inv.status != "pending" or inv.expires_at < _now() or family_full:
        return None
    return inv.id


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

    if user.status in ("inactive", "suspended"):
        raise AppException(
            "ACCOUNT_DISABLED", "Akun ini sedang dinonaktifkan. Hubungi pengurus klub.", 403
        )
    if await _is_staff_account(db, user.id):
        # Defense in depth / role changed after the invitation was issued —
        # same rule/code as create_invitation's EMAIL_IS_STAFF (by role, not
        # by "no RegistrantProfile": that also matches legitimate bare
        # self-registered or SSO accounts).
        raise AppException("EMAIL_IS_STAFF", _GENERIC_EMAIL_CONFLICT, 409)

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


async def accept_google(db: AsyncSession, invitation_id: uuid.UUID, email: str, name: str, oauth_id: str) -> User:
    """Accept a family invitation with Google (undangan-google.md §Backend point 2, kind=family).

    Same rules as accept_new/accept_login (shared via _lock_invitation_row,
    _is_staff_account, _notify_inviter_accepted), minus password:
    - existing user: accept_login's checks (inactive/suspended, staff account,
      profile/family_owner rules, children rule) — just no password to verify.
    - new user: accept_new's creation, but name comes from Google, phone is ""
      (same shape as accept_login attaching a profile to an existing user),
      and the account is already verified/linked instead of password-based.
    Raises oauth.InviteEmailMismatch before anything is touched when the
    Google account's email isn't the invitation's email.
    """
    from app.api.v1.auth.oauth import InviteEmailMismatch

    inv = await _lock_invitation_row(db, invitation_id=invitation_id)
    if email != inv.email:
        raise InviteEmailMismatch(inv.email)

    user = (await db.execute(select(User).where(func.lower(User.email) == email))).scalar_one_or_none()
    if user is not None:
        if user.status in ("inactive", "suspended"):
            raise AppException("ACCOUNT_DISABLED", "Akun ini sedang dinonaktifkan. Hubungi pengurus klub.", 403)
        if await _is_staff_account(db, user.id):
            raise AppException("EMAIL_IS_STAFF", _GENERIC_EMAIL_CONFLICT, 409)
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
        user.status = "active"
        user.is_verified = True
        user.oauth_provider = "google"
        user.oauth_id = oauth_id
    else:
        role = await registrant_role(db, "parent")
        user = User(
            id=uuid.uuid4(), name=name, email=email, password_hash=None,
            status="active", is_verified=True, oauth_provider="google", oauth_id=oauth_id,
        )
        db.add(user)
        await db.flush()
        db.add(RegistrantProfile(
            user_id=user.id, kind="parent", phone="", relation=inv.relation, family_owner_id=inv.owner_id,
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


# ── Riwayat lomba (desain v6, papan 3.6) ────────────────────────────────────
# Owner decision 1: results reported by parents count immediately — there is
# no verification state anywhere here (contrast AthleteInjury.status, which
# has one). Input fields arrive as plain str/float on RaceResultIn/*UpdateIn
# so every validation failure can carry the contract's own error code
# (RACE_NAME_REQUIRED, RACE_DATE_INVALID, ...) instead of FastAPI's generic
# pydantic 422 body — the same reason upload_document parses valid_until by
# hand instead of typing it as `date` on the pydantic model.

_EVENT_LABELS = {
    "sprint_200": "Sprint 200 m", "m500": "500 m", "m1000": "1.000 m",
    "classic_slalom": "Classic slalom", "speed_slalom": "Speed slalom", "battle_slide": "Battle slide",
}
_EVENT_DISCIPLINE = {
    "sprint_200": "Speed", "m500": "Speed", "m1000": "Speed",
    "classic_slalom": "Slalom", "speed_slalom": "Slalom", "battle_slide": "Slalom",
}
_MEDAL_LABELS = {"emas": "Emas", "perak": "Perak", "perunggu": "Perunggu"}
_MEDAL_RANK = {"emas": 3, "perak": 2, "perunggu": 1}
#: contract §Owner decisions 6: historical races allowed, but not before this.
RACE_MIN_DATE = date(2000, 1, 1)
#: contract §Data model: "race" kind may repeat (contract §Data model: max 3, service-enforced).
RACE_FILE_MAX = 3


def _race_not_found() -> AppException:
    return AppException("RACE_NOT_FOUND", "Lomba tidak ditemukan.", 404)


def _result_not_found() -> AppException:
    return AppException("RESULT_NOT_FOUND", "Hasil lomba tidak ditemukan.", 404)


def _race_file_not_found() -> AppException:
    return AppException("RACE_FILE_NOT_FOUND", "Lampiran tidak ditemukan.", 404)


def _race_file_limit() -> AppException:
    return AppException("RACE_FILE_LIMIT", "Maksimal 3 lampiran per lomba.", 409)


def _name_key(name: str) -> str:
    """Case/space-insensitive dedupe key (contract §Data model: 'lower + collapsed spaces')."""
    return " ".join(name.split()).lower()


def _collapse_spaces(value: str) -> str:
    return " ".join(value.split())


RACE_NAME_MAX = 150
RACE_LOCATION_MAX = 150
RACE_RESULT_TEXT_MAX = 50


def _check_name_length(name: str) -> None:
    if len(name) > RACE_NAME_MAX:
        raise AppException("RACE_NAME_TOO_LONG", "Nama lomba terlalu panjang (maks. 150 huruf).", 422)


def _check_location_length(location: str | None) -> None:
    if location is not None and len(location) > RACE_LOCATION_MAX:
        raise AppException("RACE_LOCATION_TOO_LONG", "Lokasi terlalu panjang (maks. 150 huruf).", 422)


def _check_result_text_length(result_text: str | None) -> None:
    if result_text is not None and len(result_text) > RACE_RESULT_TEXT_MAX:
        raise AppException("RACE_RESULT_TOO_LONG", "Hasil lomba terlalu panjang (maks. 50 huruf).", 422)


def _parse_race_date(raw: str | None) -> date:
    if raw is None or not raw.strip():
        raise AppException("RACE_DATE_INVALID", "Tanggal lomba tidak valid.", 422)
    try:
        parsed = date.fromisoformat(raw.strip())
    except ValueError:
        raise AppException("RACE_DATE_INVALID", "Tanggal lomba tidak valid.", 422) from None
    if parsed > club_today() or parsed < RACE_MIN_DATE:
        raise AppException("RACE_DATE_INVALID", "Tanggal lomba tidak valid.", 422)
    return parsed


def _seconds_to_ms(seconds: float) -> int:
    return round(seconds * 1000)


def _fmt_sec_num(ms: int) -> str:
    return f"{ms / 1000:.1f}".replace(".", ",")


def _fmt_time(ms: int) -> str:
    """The ONE place that turns a timed result into display text.

    Owner decision: under 60 s stays "24,6 dtk"; 60 s and over switches to
    "m:ss,d" (design's 500 m example: "1:04,2") — never "64,2 dtk". Works in
    tenths of a second (integers) instead of float seconds so 59.95 s
    rounds to "1:00,0", not "60,0 dtk" or "0:60,0" (round-half-to-even on
    the float would be fragile here; integer divmod is exact).
    """
    deci = round(ms / 100)  # nearest tenth of a second
    minutes, rem = divmod(deci, 600)
    secs, tenths = divmod(rem, 10)
    if minutes > 0:
        return f"{minutes}:{secs:02d},{tenths}"
    return f"{secs},{tenths} dtk"


def _result_label(event: str, time_ms: int | None, result_text: str | None) -> str:
    if event in TIMED_RACE_EVENTS:
        return _fmt_time(time_ms) if time_ms is not None else "—"
    return result_text or "—"


def _rank_label(rank: int | None, field_size: int | None) -> str:
    if rank is None:
        return "—"
    if field_size is not None:
        return f"{rank} dari {field_size}"
    return str(rank)


def _validate_result_fields(
    event: str | None, time_seconds: float | None, result_text: str | None,
    rank: int | None, field_size: int | None, medal: str | None,
) -> tuple[int | None, str | None]:
    """Validate + normalize one result's fields (contract §API error codes).

    Returns (time_ms, result_text) — exactly one of which is non-None,
    matching which kind `event` is.
    """
    if event not in RACE_EVENTS:
        raise AppException("RACE_EVENT_INVALID", "Nomor lomba tidak dikenali.", 422)
    time_ms: int | None = None
    if event in TIMED_RACE_EVENTS:
        if time_seconds is None or time_seconds <= 0:
            raise AppException("RACE_TIME_REQUIRED", "Isi waktu dalam detik, mis. 24,6.", 422)
        time_ms = _seconds_to_ms(time_seconds)
        if time_ms >= MAX_RACE_TIME_MS:
            raise AppException("RACE_TIME_REQUIRED", "Isi waktu dalam detik, mis. 24,6.", 422)
        result_text = None
    else:
        if not result_text:
            raise AppException("RACE_RESULT_REQUIRED", "Isi hasil lomba.", 422)
        _check_result_text_length(result_text)
    if rank is not None and rank < 1:
        raise AppException("RACE_RANK_INVALID", "Peringkat tidak valid.", 422)
    if field_size is not None and (rank is None or field_size < rank):
        raise AppException("RACE_RANK_INVALID", "Peringkat tidak valid.", 422)
    if medal is not None and medal not in RACE_MEDALS:
        raise AppException("RACE_MEDAL_INVALID", "Pilih medali yang valid.", 422)
    return time_ms, result_text


async def _find_race(db: AsyncSession, athlete_id: uuid.UUID, name_key: str, race_date_: date) -> AthleteRace | None:
    return (
        await db.execute(
            select(AthleteRace).where(
                AthleteRace.athlete_id == athlete_id, AthleteRace.name_key == name_key,
                AthleteRace.race_date == race_date_,
            )
        )
    ).scalar_one_or_none()


async def _own_race(db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID) -> tuple[Athlete, AthleteRace]:
    athlete = await _own_athlete(db, user, athlete_id)
    race = await db.get(AthleteRace, race_id)
    if race is None or race.athlete_id != athlete.id:
        raise _race_not_found()
    return athlete, race


async def _own_race_for_update(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID,
) -> tuple[Athlete, AthleteRace]:
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    race = await db.get(AthleteRace, race_id)
    if race is None or race.athlete_id != athlete.id:
        raise _race_not_found()
    return athlete, race


async def _own_race_result(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID, result_id: uuid.UUID,
) -> tuple[Athlete, AthleteRace, AthleteRaceResult]:
    athlete, race = await _own_race(db, user, athlete_id, race_id)
    result = await db.get(AthleteRaceResult, result_id)
    if result is None or result.race_id != race.id:
        raise _result_not_found()
    return athlete, race, result


async def _own_race_file(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID, file_id: uuid.UUID,
) -> tuple[Athlete, AthleteRace, AthleteFile]:
    athlete, race = await _own_race(db, user, athlete_id, race_id)
    file = await db.get(AthleteFile, file_id)
    if file is None or file.race_id != race.id or file.kind != "race":
        raise _race_file_not_found()
    return athlete, race, file


async def _race_files(db: AsyncSession, race_id: uuid.UUID) -> list[AthleteFile]:
    return list(
        (
            await db.execute(
                select(AthleteFile).where(AthleteFile.race_id == race_id, AthleteFile.kind == "race")
                .order_by(AthleteFile.created_at)
            )
        ).scalars().all()
    )


async def _pb_new_map(db: AsyncSession, athlete_id: uuid.UUID) -> dict[uuid.UUID, bool]:
    """result_id -> is_pb_new, over ALL of this athlete's timed results.

    contract §PB rule: strictly lower than every EARLIER result of that
    event (by race_date, then created_at); the first ever result of an
    event is never PB BARU, and a tie (equal, not lower) is never PB BARU.
    """
    rows = (
        await db.execute(
            select(AthleteRaceResult)
            .join(AthleteRace, AthleteRace.id == AthleteRaceResult.race_id)
            .where(AthleteRace.athlete_id == athlete_id, AthleteRaceResult.event.in_(TIMED_RACE_EVENTS))
            .order_by(AthleteRace.race_date, AthleteRaceResult.created_at)
        )
    ).scalars().all()
    pb_map: dict[uuid.UUID, bool] = {}
    best_by_event: dict[str, int] = {}
    for result in rows:
        best = best_by_event.get(result.event)
        pb_map[result.id] = best is not None and result.time_ms < best
        if best is None or result.time_ms < best:
            best_by_event[result.event] = result.time_ms
    return pb_map


def _build_race_out(
    race: AthleteRace, results: list[AthleteRaceResult], files: list[AthleteFile], pb_map: dict[uuid.UUID, bool],
) -> RaceOut:
    disciplines = {_EVENT_DISCIPLINE[r.event] for r in results}
    discipline = next(iter(disciplines)) if len(disciplines) == 1 else "Campuran"

    result_outs = [
        RaceResultOut(
            id=r.id, event=r.event, event_label=_EVENT_LABELS[r.event], time_ms=r.time_ms,
            result_label=_result_label(r.event, r.time_ms, r.result_text), rank=r.rank, field_size=r.field_size,
            rank_label=_rank_label(r.rank, r.field_size), medal=r.medal, is_pb_new=pb_map.get(r.id, False),
        )
        for r in results
    ]

    best_medal: str | None = None
    for r in results:
        if r.medal and _MEDAL_RANK[r.medal] > _MEDAL_RANK.get(best_medal, 0):
            best_medal = r.medal
    if best_medal:
        best_label = _MEDAL_LABELS[best_medal]
    else:
        ranked = [r for r in results if r.rank is not None]
        chosen = min(ranked, key=lambda r: r.rank) if ranked else results[0]
        best_label = _result_label(chosen.event, chosen.time_ms, chosen.result_text)

    file_outs = [
        RaceFileOut(id=f.id, content_type=f.content_type, is_pdf=f.content_type == "application/pdf", label=f"Lampiran {i + 1}")
        for i, f in enumerate(files)
    ]
    return RaceOut(
        id=race.id, name=race.name, date=race.race_date, location=race.location, discipline=discipline,
        coach_note=race.coach_note, best_label=best_label, results=result_outs, files=file_outs,
    )


async def _race_out(db: AsyncSession, athlete_id: uuid.UUID, race_id: uuid.UUID) -> RaceOut:
    race = await db.get(AthleteRace, race_id)
    results = (
        await db.execute(
            select(AthleteRaceResult).where(AthleteRaceResult.race_id == race_id)
            .order_by(AthleteRaceResult.created_at)
        )
    ).scalars().all()
    files = await _race_files(db, race_id)
    pb_map = await _pb_new_map(db, athlete_id)
    return _build_race_out(race, list(results), files, pb_map)


async def get_races(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> RacesPageOut:
    athlete = await _own_athlete(db, user, athlete_id)
    races = (
        await db.execute(
            select(AthleteRace).where(AthleteRace.athlete_id == athlete.id)
            .order_by(AthleteRace.race_date.desc(), AthleteRace.created_at.desc())
        )
    ).scalars().all()
    race_ids = [r.id for r in races]

    results_by_race: dict[uuid.UUID, list[AthleteRaceResult]] = {rid: [] for rid in race_ids}
    files_by_race: dict[uuid.UUID, list[AthleteFile]] = {rid: [] for rid in race_ids}
    if race_ids:
        all_results = (
            await db.execute(
                select(AthleteRaceResult).where(AthleteRaceResult.race_id.in_(race_ids))
                .order_by(AthleteRaceResult.created_at)
            )
        ).scalars().all()
        for r in all_results:
            results_by_race[r.race_id].append(r)
        all_files = (
            await db.execute(
                select(AthleteFile).where(AthleteFile.race_id.in_(race_ids), AthleteFile.kind == "race")
                .order_by(AthleteFile.created_at)
            )
        ).scalars().all()
        for f in all_files:
            files_by_race[f.race_id].append(f)

    pb_map = await _pb_new_map(db, athlete.id)
    race_outs = [_build_race_out(race, results_by_race[race.id], files_by_race[race.id], pb_map) for race in races]

    medals = {"emas": 0, "perak": 0, "perunggu": 0}
    for rs in results_by_race.values():
        for r in rs:
            if r.medal:
                medals[r.medal] += 1

    sprint_entries: list[tuple[AthleteRace, AthleteRaceResult]] = []
    for race in reversed(races):  # races is desc; reverse -> ascending by race_date
        for r in results_by_race[race.id]:
            if r.event == "sprint_200":
                sprint_entries.append((race, r))
    pb_chart = [PbChartPointOut(race_id=race.id, date=race.race_date, ms=r.time_ms) for race, r in sprint_entries]

    pb_200 = None
    if sprint_entries:
        overall_best = min(r.time_ms for _race, r in sprint_entries)
        first_year = min(race.race_date.year for race, _r in sprint_entries)
        first_year_best = min(r.time_ms for race, r in sprint_entries if race.race_date.year == first_year)
        diff_ms = first_year_best - overall_best
        sub_text = None
        if diff_ms != 0:
            sign = "−" if diff_ms > 0 else "+"
            sub_text = f"dtk · {sign}{_fmt_sec_num(abs(diff_ms))} sejak {first_year}"
        pb_200 = RacePbOut(ms=overall_best, sub_text=sub_text)

    years = sorted({race.race_date.year for race in races}, reverse=True)
    return RacesPageOut(
        stats=RaceStatsOut(races=len(races), medals=RaceMedalsOut(**medals), pb_200=pb_200),
        pb_chart=pb_chart, years=years, races=race_outs,
    )


async def _find_or_create_race(
    db: AsyncSession, athlete: Athlete, user: User, name: str, name_key: str, race_date_: date, location: str | None,
) -> tuple[AthleteRace, bool]:
    existing = await _find_race(db, athlete.id, name_key, race_date_)
    if existing is not None:
        return existing, False
    race = AthleteRace(
        id=uuid.uuid4(), athlete_id=athlete.id, name=name, name_key=name_key, race_date=race_date_,
        location=location, created_by=user.id,
    )
    try:
        # The lookup above has a race window (two requests both miss it
        # before either inserts); uq_athlete_races_name_date is the real
        # guarantee — the loser rolls back only its SAVEPOINT and re-reads
        # the winner's committed row, so "same new race" concurrently always
        # ends in exactly one race, not an error (contract §Tests).
        async with db.begin_nested():
            db.add(race)
            await db.flush()
        return race, True
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        existing = await _find_race(db, athlete.id, name_key, race_date_)
        if existing is None:
            raise
        return existing, False


async def add_race_result(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, body: RaceResultIn,
) -> tuple[RaceOut, bool]:
    """contract §API POST .../races/results: find-or-create the race (by
    name_key + date), then add one result. Returns (race, was_new_race).
    """
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    name = (body.name or "").strip()
    if not name:
        raise AppException("RACE_NAME_REQUIRED", "Isi nama lomba dulu.", 422)
    name = _collapse_spaces(name)
    _check_name_length(name)
    race_date_ = _parse_race_date(body.date)
    _check_location_length(body.location)
    time_ms, result_text = _validate_result_fields(
        body.event, body.time_seconds, body.result_text, body.rank, body.field_size, body.medal,
    )
    name_key = _name_key(name)
    race, was_new = await _find_or_create_race(db, athlete, user, name, name_key, race_date_, body.location)

    result = AthleteRaceResult(
        id=uuid.uuid4(), race_id=race.id, event=body.event, time_ms=time_ms, result_text=result_text,
        rank=body.rank, field_size=body.field_size, medal=body.medal,
    )
    try:
        # Same reasoning as `_find_or_create_race`: uq_athlete_race_results_race_event
        # is what actually decides "same event twice in one race" under
        # concurrency, not just this request's own earlier reads.
        async with db.begin_nested():
            db.add(result)
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise AppException("RACE_EVENT_EXISTS", "Nomor ini sudah ada di lomba yang sama.", 409) from None

    await db.commit()
    return await _race_out(db, athlete.id, race.id), was_new


async def update_race(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID, body: RaceUpdateIn,
) -> tuple[RaceOut, list[str]]:
    athlete, race = await _own_race_for_update(db, user, athlete_id, race_id)
    new_name = race.name if body.name is None else body.name
    if body.name is not None and not new_name:
        raise AppException("RACE_NAME_REQUIRED", "Isi nama lomba dulu.", 422)
    if body.name is not None:
        new_name = _collapse_spaces(new_name)
        _check_name_length(new_name)
    new_date = race.race_date if body.date is None else _parse_race_date(body.date)
    new_location = race.location if body.location is None else body.location
    _check_location_length(new_location)
    new_name_key = _name_key(new_name)

    changed = [
        f for f, before, after in (
            ("name", race.name, new_name), ("date", race.race_date, new_date), ("location", race.location, new_location),
        ) if before != after
    ]

    if new_name_key != race.name_key or new_date != race.race_date:
        conflict = await _find_race(db, athlete.id, new_name_key, new_date)
        if conflict is not None and conflict.id != race.id:
            raise AppException("RACE_EXISTS", "Sudah ada lomba dengan nama dan tanggal ini.", 409)

    try:
        async with db.begin_nested():
            race.name, race.name_key, race.race_date, race.location = new_name, new_name_key, new_date, new_location
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise AppException("RACE_EXISTS", "Sudah ada lomba dengan nama dan tanggal ini.", 409) from None

    await db.commit()
    return await _race_out(db, athlete.id, race.id), changed


async def update_race_result(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID, result_id: uuid.UUID,
    body: RaceResultUpdateIn,
) -> tuple[RaceOut, list[str]]:
    athlete, race, result = await _own_race_result(db, user, athlete_id, race_id, result_id)
    new_event = result.event if body.event is None else body.event

    if body.time_seconds is not None:
        time_seconds = body.time_seconds
    elif new_event == result.event and result.time_ms is not None:
        time_seconds = result.time_ms / 1000
    else:
        time_seconds = None

    if body.result_text is not None:
        result_text = body.result_text
    elif new_event == result.event:
        result_text = result.result_text
    else:
        result_text = None

    new_rank = result.rank if body.rank is None else body.rank
    new_field_size = result.field_size if body.field_size is None else body.field_size
    new_medal = result.medal if body.medal is None else body.medal
    time_ms, result_text = _validate_result_fields(new_event, time_seconds, result_text, new_rank, new_field_size, new_medal)

    before = {
        "event": result.event, "rank": result.rank, "field_size": result.field_size, "medal": result.medal,
        "time_ms": result.time_ms, "result_text": result.result_text,
    }
    try:
        async with db.begin_nested():
            result.event, result.time_ms, result.result_text = new_event, time_ms, result_text
            result.rank, result.field_size, result.medal = new_rank, new_field_size, new_medal
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise AppException("RACE_EVENT_EXISTS", "Nomor ini sudah ada di lomba yang sama.", 409) from None

    after = {
        "event": result.event, "rank": result.rank, "field_size": result.field_size, "medal": result.medal,
        "time_ms": result.time_ms, "result_text": result.result_text,
    }
    changed = [f for f in before if before[f] != after[f]]
    await db.commit()
    return await _race_out(db, athlete.id, race.id), changed


async def delete_race_result(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID, result_id: uuid.UUID,
) -> tuple[uuid.UUID, bool]:
    """contract §API: deleting the last result deletes the race (and its
    files). Returns (race_id, race_deleted).
    """
    athlete, race, result = await _own_race_result(db, user, athlete_id, race_id, result_id)
    race_id_value = race.id
    await db.delete(result)
    await db.flush()
    remaining = (await db.execute(select(AthleteRaceResult.id).where(AthleteRaceResult.race_id == race.id))).first()
    race_deleted = remaining is None
    files: list[AthleteFile] = []
    if race_deleted:
        files = await _race_files(db, race.id)
        await db.delete(race)
    await db.commit()
    for f in files:
        storage.remove_file(athlete.id, f.id, f.ext, f.has_thumb)
    return race_id_value, race_deleted


async def delete_race(db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID) -> None:
    athlete, race = await _own_race(db, user, athlete_id, race_id)
    files = await _race_files(db, race.id)
    await db.delete(race)
    await db.commit()
    for f in files:
        storage.remove_file(athlete.id, f.id, f.ext, f.has_thumb)


async def _race_file_count(db: AsyncSession, race_id: uuid.UUID) -> int:
    rows = await db.execute(select(AthleteFile.id).where(AthleteFile.race_id == race_id, AthleteFile.kind == "race"))
    return len(rows.all())


async def add_race_file(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID, upload,
) -> tuple[AthleteFile, int]:
    """The athlete row is locked for the whole check-then-insert — same
    shape as add_contact's cap / add_photo's gallery cap. Returns (file, idx)
    where idx is the attachment's 1-based position for its label.
    """
    athlete, race = await _own_race_for_update(db, user, athlete_id, race_id)
    count = await _race_file_count(db, race.id)
    if count >= RACE_FILE_MAX:
        raise _race_file_limit()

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

    row = AthleteFile(
        id=file_id, athlete_id=athlete.id, race_id=race.id, kind="race", content_type=content_type, ext=ext,
        size_bytes=len(raw), width=width, height=height, has_thumb=has_thumb, valid_until=None, is_cover=False,
        uploaded_by=user.id,
    )
    try:
        db.add(row)
        await db.commit()
    except Exception:
        await db.rollback()
        storage.remove_file(athlete.id, file_id, ext, has_thumb)
        raise
    await db.refresh(row)
    return row, count + 1


def race_file_out(file: AthleteFile, idx: int) -> RaceFileOut:
    return RaceFileOut(id=file.id, content_type=file.content_type, is_pdf=file.content_type == "application/pdf", label=f"Lampiran {idx}")


async def delete_race_file(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID, file_id: uuid.UUID,
) -> AthleteFile:
    athlete, race, file = await _own_race_file(db, user, athlete_id, race_id, file_id)
    await db.delete(file)
    await db.commit()
    storage.remove_file(athlete.id, file.id, file.ext, file.has_thumb)
    return file


async def get_race_file(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, race_id: uuid.UUID, file_id: uuid.UUID,
):
    athlete, race, file = await _own_race_file(db, user, athlete_id, race_id, file_id)
    return file, storage.file_path(athlete.id, file.id, file.ext)


# ── Komposisi tubuh (desain v6, papan 3.5) ──────────────────────────────────
# Owner decision 2: fat_kg and BMI are derived here, never stored. Owner
# decision 6: every stored number is an integer tenths value — _to_tenths /
# _from_tenths is the one conversion both directions go through, round half
# up via Decimal (contract §Pitfalls: "no floats in DB").

HEIGHT_MIN_CM, HEIGHT_MAX_CM = 50, 220
WEIGHT_MIN_KG, WEIGHT_MAX_KG = 5, 150
FAT_MIN_PCT, FAT_MAX_PCT = 2, 60
MEASURED_BY_MAX = 60
#: contract §Owner decisions 5: never before this, regardless of birth date.
MEASUREMENT_MIN_DATE = date(2000, 1, 1)


def _measurement_not_found() -> AppException:
    return AppException("MEASUREMENT_NOT_FOUND", "Pengukuran tidak ditemukan.", 404)


def _to_tenths(value: float) -> int:
    """float -> integer tenths, round half up (contract: '1 decimal, round

    half up on input, store as integer tenths'). Goes through Decimal(str(...))
    rather than value * 10 directly so a value like 27.45 from JSON doesn't
    inherit a stray binary-float remainder before rounding.
    """
    return int(Decimal(str(value)).scaleb(1).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _from_tenths(value: int | None) -> float | None:
    return None if value is None else value / 10


def _round1(value: float) -> float:
    """Round a DERIVED number (BMI, fat_kg, a delta) to 1 decimal, half up —

    these are never stored, so they go through Decimal at display time
    instead of at insert time, same rounding rule either way.
    """
    return float(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _fmt1(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def _parse_measurement_date(raw: str | None, athlete_birth: date) -> date:
    if raw is None or not raw.strip():
        raise AppException("MEASUREMENT_DATE_INVALID", "Tanggal pengukuran tidak valid.", 422)
    try:
        parsed = date.fromisoformat(raw.strip())
    except ValueError:
        raise AppException("MEASUREMENT_DATE_INVALID", "Tanggal pengukuran tidak valid.", 422) from None
    if parsed > club_today() or parsed < athlete_birth or parsed < MEASUREMENT_MIN_DATE:
        raise AppException("MEASUREMENT_DATE_INVALID", "Tanggal pengukuran tidak valid.", 422)
    return parsed


def _validate_measurement_fields(
    weight_kg: float | None, height_cm: float | None, fat_pct: float | None,
    muscle_kg: float | None, skeletal_kg: float | None, measured_by: str | None,
) -> tuple[int, int | None, int | None, int | None, int | None, str | None]:
    """Validate + normalize one measurement's fields (contract §API error codes).

    Returns the integer-tenths values that go straight onto the model.
    """
    if weight_kg is None:
        raise AppException("WEIGHT_REQUIRED", "Isi berat badan.", 422)
    weight_hg = _to_tenths(weight_kg)
    if weight_hg < WEIGHT_MIN_KG * 10 or weight_hg > WEIGHT_MAX_KG * 10:
        raise AppException(
            "WEIGHT_OUT_OF_RANGE", f"Berat badan harus {WEIGHT_MIN_KG}–{WEIGHT_MAX_KG} kg.", 422,
        )

    height_mm: int | None = None
    if height_cm is not None:
        height_mm = _to_tenths(height_cm)
        if height_mm < HEIGHT_MIN_CM * 10 or height_mm > HEIGHT_MAX_CM * 10:
            raise AppException(
                "HEIGHT_OUT_OF_RANGE", f"Tinggi badan harus {HEIGHT_MIN_CM}–{HEIGHT_MAX_CM} cm.", 422,
            )

    fat_pct_x10: int | None = None
    if fat_pct is not None:
        fat_pct_x10 = _to_tenths(fat_pct)
        if fat_pct_x10 < FAT_MIN_PCT * 10 or fat_pct_x10 > FAT_MAX_PCT * 10:
            raise AppException(
                "FAT_OUT_OF_RANGE", f"Lemak tubuh harus {FAT_MIN_PCT}–{FAT_MAX_PCT}%.", 422,
            )

    muscle_hg: int | None = None
    if muscle_kg is not None:
        muscle_hg = _to_tenths(muscle_kg)
        if muscle_hg <= 0 or muscle_hg >= weight_hg:
            raise AppException(
                "MUSCLE_OUT_OF_RANGE", "Massa otot harus lebih dari 0 dan kurang dari berat badan.", 422,
            )

    skeletal_hg: int | None = None
    if skeletal_kg is not None:
        skeletal_hg = _to_tenths(skeletal_kg)
        if skeletal_hg <= 0 or skeletal_hg >= weight_hg or (muscle_hg is not None and skeletal_hg > muscle_hg):
            raise AppException(
                "SKELETAL_OUT_OF_RANGE",
                "Otot rangka harus lebih dari 0, kurang dari berat badan, dan tidak lebih dari massa otot.",
                422,
            )

    if measured_by is not None and len(measured_by) > MEASURED_BY_MAX:
        raise AppException(
            "MEASURED_BY_TOO_LONG", f"Nama yang mengukur terlalu panjang (maks. {MEASURED_BY_MAX} huruf).", 422,
        )

    return weight_hg, height_mm, fat_pct_x10, muscle_hg, skeletal_hg, measured_by


async def _own_measurement(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, measurement_id: uuid.UUID,
) -> tuple[Athlete, AthleteMeasurement]:
    athlete = await _own_athlete(db, user, athlete_id)
    m = await db.get(AthleteMeasurement, measurement_id)
    if m is None or m.athlete_id != athlete.id:
        raise _measurement_not_found()
    return athlete, m


async def _own_measurement_for_update(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, measurement_id: uuid.UUID,
) -> tuple[Athlete, AthleteMeasurement]:
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    m = await db.get(AthleteMeasurement, measurement_id)
    if m is None or m.athlete_id != athlete.id:
        raise _measurement_not_found()
    return athlete, m


async def _all_measurements(db: AsyncSession, athlete_id: uuid.UUID) -> list[AthleteMeasurement]:
    return list(
        (
            await db.execute(
                select(AthleteMeasurement).where(AthleteMeasurement.athlete_id == athlete_id)
                .order_by(AthleteMeasurement.measured_on)
            )
        ).scalars().all()
    )


def _height_source(rows: list[AthleteMeasurement], idx: int) -> tuple[float | None, date | None, bool]:
    """The height BMI uses for rows[idx] (contract §Owner decisions 2): its

    own height if recorded, else the nearest EARLIER row (by measured_on,
    rows is sorted ascending) that has one, else nothing at all.
    Returns (height_used_cm, source_date, carried).
    """
    row = rows[idx]
    if row.height_mm is not None:
        return _from_tenths(row.height_mm), row.measured_on, False
    for j in range(idx - 1, -1, -1):
        if rows[j].height_mm is not None:
            return _from_tenths(rows[j].height_mm), rows[j].measured_on, True
    return None, None, False


def _build_points(rows: list[AthleteMeasurement]) -> list[PointOut]:
    points = []
    for idx, row in enumerate(rows):
        height_used_cm, _source_date, carried = _height_source(rows, idx)
        own_height_cm = _from_tenths(row.height_mm)
        weight_kg = _from_tenths(row.weight_hg)
        bmi = _round1(weight_kg / ((height_used_cm / 100) ** 2)) if height_used_cm is not None else None
        fat_pct = _from_tenths(row.fat_pct_x10)
        fat_kg = _round1(weight_kg * fat_pct / 100) if fat_pct is not None else None
        points.append(PointOut(
            id=row.id, date=row.measured_on, height_cm=own_height_cm, height_used_cm=height_used_cm,
            height_carried=carried, weight_kg=weight_kg, bmi=bmi, fat_pct=fat_pct, fat_kg=fat_kg,
            muscle_kg=_from_tenths(row.muscle_hg), skeletal_kg=_from_tenths(row.skeletal_hg),
            measured_by=row.measured_by,
        ))
    return points


#: CardsOut.deltas key -> the PointOut attribute it diffs (contract §API).
_DELTA_FIELDS = {
    "weight": "weight_kg", "bmi": "bmi", "fat_pct": "fat_pct",
    "fat_kg": "fat_kg", "muscle": "muscle_kg", "skeletal": "skeletal_kg",
}


def _delta_str(diff: float) -> str:
    if abs(diff) < 0.05:
        return "TETAP"
    return ("↑ " if diff > 0 else "↓ ") + _fmt1(abs(diff))


def _delta_for(points: list[PointOut], attr: str) -> str | None:
    """This − the previous measurement that HAS this value (contract §API):

    walk backwards from just before the latest point for the first one
    where `attr` isn't None; null when there is no such earlier point.
    """
    if len(points) < 2:
        return None
    latest_val = getattr(points[-1], attr)
    if latest_val is None:
        return None
    for point in reversed(points[:-1]):
        prev_val = getattr(point, attr)
        if prev_val is not None:
            return _delta_str(latest_val - prev_val)
    return None


def _deltas_out(points: list[PointOut]) -> DeltasOut:
    return DeltasOut(**{key: _delta_for(points, attr) for key, attr in _DELTA_FIELDS.items()})


async def _point_for(db: AsyncSession, athlete_id: uuid.UUID, measurement_id: uuid.UUID) -> PointOut:
    rows = await _all_measurements(db, athlete_id)
    points = _build_points(rows)
    idx = next(i for i, row in enumerate(rows) if row.id == measurement_id)
    return points[idx]


async def _measurements_page(db: AsyncSession, athlete_id: uuid.UUID) -> MeasurementsPageOut:
    """The measurement-building part of `get_measurements`, factored out so
    a caller that already loaded + checked the Athlete (home_service's
    `_measurement`) can reuse it without `get_measurements` re-running
    `_own_athlete` — which re-fetches the whole Athlete + coach_profile
    selectin chain just to throw it away (contract review point 2: that
    extra round trip was most of one GET /home's 59 SELECTs). Behaviour and
    return value are unchanged either way; `get_measurements` just calls
    this after its own access check instead of inlining it.
    """
    rows = await _all_measurements(db, athlete_id)
    if not rows:
        return MeasurementsPageOut(latest=None, series=[], history=[])

    points = _build_points(rows)
    latest_row = rows[-1]
    latest_point = points[-1]
    height_used_cm, source_date, carried = _height_source(rows, len(rows) - 1)
    cards = CardsOut(
        date=latest_point.date, measured_by=latest_point.measured_by, height_cm=latest_point.height_cm,
        height_last_cm=height_used_cm if carried else None,
        height_last_date=source_date if carried else None,
        deltas=_deltas_out(points), coach_note=latest_row.coach_note,
    )
    return MeasurementsPageOut(latest=cards, series=points, history=list(reversed(points)))


async def get_measurements(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> MeasurementsPageOut:
    athlete = await _own_athlete(db, user, athlete_id)
    return await _measurements_page(db, athlete.id)


async def add_measurement(db: AsyncSession, user: User, athlete_id: uuid.UUID, body: MeasurementIn) -> PointOut:
    athlete = await _own_athlete_for_update(db, user, athlete_id)
    measured_on = _parse_measurement_date(body.date, athlete.birth_date)
    weight_hg, height_mm, fat_pct_x10, muscle_hg, skeletal_hg, measured_by = _validate_measurement_fields(
        body.weight_kg, body.height_cm, body.fat_pct, body.muscle_kg, body.skeletal_kg, body.measured_by,
    )
    row = AthleteMeasurement(
        id=uuid.uuid4(), athlete_id=athlete.id, measured_on=measured_on, height_mm=height_mm, weight_hg=weight_hg,
        fat_pct_x10=fat_pct_x10, muscle_hg=muscle_hg, skeletal_hg=skeletal_hg, measured_by=measured_by,
        created_by=user.id,
    )
    try:
        # Same shape as add_contact / _find_or_create_race: the pre-check
        # inside _own_athlete_for_update's lock still leaves a race window
        # against another transaction that hasn't committed yet;
        # uq_athlete_measurements_date is what actually decides it.
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise AppException("MEASUREMENT_DATE_EXISTS", "Sudah ada pengukuran pada tanggal ini.", 409) from None

    await db.commit()
    return await _point_for(db, athlete.id, row.id)


async def update_measurement(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, measurement_id: uuid.UUID, body: MeasurementUpdateIn,
) -> tuple[PointOut, list[str]]:
    """PATCH .../measurements/{id}: partial, nullable fields clearable with

    null (contract §API). `body.model_fields_set` — not `is None` — is what
    tells apart "field absent, keep it" from "field sent as null, clear it".
    """
    athlete, m = await _own_measurement_for_update(db, user, athlete_id, measurement_id)
    fields = body.model_fields_set

    measured_on = _parse_measurement_date(body.date, athlete.birth_date) if "date" in fields else m.measured_on
    weight_kg = body.weight_kg if "weight_kg" in fields else _from_tenths(m.weight_hg)
    height_cm = body.height_cm if "height_cm" in fields else _from_tenths(m.height_mm)
    fat_pct = body.fat_pct if "fat_pct" in fields else _from_tenths(m.fat_pct_x10)
    muscle_kg = body.muscle_kg if "muscle_kg" in fields else _from_tenths(m.muscle_hg)
    skeletal_kg = body.skeletal_kg if "skeletal_kg" in fields else _from_tenths(m.skeletal_hg)
    measured_by = body.measured_by if "measured_by" in fields else m.measured_by

    weight_hg, height_mm, fat_pct_x10, muscle_hg, skeletal_hg, measured_by = _validate_measurement_fields(
        weight_kg, height_cm, fat_pct, muscle_kg, skeletal_kg, measured_by,
    )

    before = {
        "date": m.measured_on, "weight_kg": m.weight_hg, "height_cm": m.height_mm, "fat_pct": m.fat_pct_x10,
        "muscle_kg": m.muscle_hg, "skeletal_kg": m.skeletal_hg, "measured_by": m.measured_by,
    }
    try:
        async with db.begin_nested():
            m.measured_on = measured_on
            m.weight_hg, m.height_mm, m.fat_pct_x10 = weight_hg, height_mm, fat_pct_x10
            m.muscle_hg, m.skeletal_hg, m.measured_by = muscle_hg, skeletal_hg, measured_by
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        raise AppException("MEASUREMENT_DATE_EXISTS", "Sudah ada pengukuran pada tanggal ini.", 409) from None

    after = {
        "date": m.measured_on, "weight_kg": m.weight_hg, "height_cm": m.height_mm, "fat_pct": m.fat_pct_x10,
        "muscle_kg": m.muscle_hg, "skeletal_kg": m.skeletal_hg, "measured_by": m.measured_by,
    }
    changed = [f for f in before if before[f] != after[f]]
    await db.commit()
    return await _point_for(db, athlete.id, m.id), changed


async def delete_measurement(db: AsyncSession, user: User, athlete_id: uuid.UUID, measurement_id: uuid.UUID) -> None:
    _, m = await _own_measurement(db, user, athlete_id, measurement_id)
    await db.delete(m)
    await db.commit()


# ── Jadwal latihan (3.2), orang tua/atlet (kontrak jadwal-latihan.md) ───────
#
# Family RSVP ("Konfirmasi hadir") and family izin write straight into the
# SAME `session_attendance` row the coach sees (models/session.py:
# `rsvp_confirmed`, `izin_by_family`) — reusing the sessions module's roster
# rule (program/level match, contract decision), roster/assignment helpers
# and attendance% pattern instead of re-deriving any of them here.

#: Izin may be submitted/cancelled any time until the session START (WIB);
#: "Sesi pengganti" and "Booking sesi tambahan" are explicitly NOT built
#: (owner decisions 2-3, kontrak jadwal-latihan.md) — no section, no button.
MAX_SCHEDULE_DAYS = 42
#: contract: "reason: sakit|sekolah|keluarga|lainnya (read the design's reason list)".
IZIN_REASON_LABELS = {
    "sakit": "Sakit",
    "sekolah": "Sekolah / ujian",
    "keluarga": "Acara keluarga",
    "lainnya": "Lainnya",
}


def _now_naive() -> datetime:
    """Naive-UTC now, matching every `DateTime(timezone=False)` column this
    writes into (same shape as sessions/service.py's own `_now()`)."""
    return datetime.now(UTC).replace(tzinfo=None)


def _session_start_local(session: TrainingSession):
    return datetime.combine(session.date, session.start_time, tzinfo=sessions_service.CLUB_TZ)


def _can_act(session: TrainingSession, now_local) -> bool:
    """Before the session's START (WIB) and not diliburkan (owner decision 1)."""
    if session.status == "diliburkan":
        return False
    return now_local < _session_start_local(session)


def _started_error() -> AppException:
    return AppException("SESSION_STARTED", "Sesi sudah dimulai; hubungi coach.", 409)


def _schedule_not_found() -> AppException:
    return AppException("NOT_FOUND", "Sesi tidak ditemukan", 404)


async def _schedule_session_for_athlete(db: AsyncSession, athlete: Athlete, session_id: uuid.UUID) -> TrainingSession:
    """The session must be in THIS athlete's roster (same rule as
    sessions.service._roster, read with the athlete's CURRENT program/level)
    — an athlete who is not active (pending/trial/cuti/nonaktif), or a
    session for a different program/level, is 404, never 403 (no IDOR across
    families/athletes/sessions, same posture as `_own_athlete`).
    """
    session = await db.get(TrainingSession, session_id)
    if session is None or athlete.status != "active" or session.program_id != athlete.program_id:
        raise _schedule_not_found()
    if session.class_level_id is not None and session.class_level_id != athlete.level_id:
        raise _schedule_not_found()
    return session


async def _get_or_create_attendance(db: AsyncSession, session_id: uuid.UUID, athlete_id: uuid.UUID) -> SessionAttendance:
    """Family actions can land well before the session's check-in window
    opens (sessions.service only snapshots session_attendance once the
    session is opened) — this is the one place a row is created early,
    purely for the family's own RSVP/izin, without touching
    `session.roster_opened_at` or the session's status.
    """
    row = (
        await db.execute(
            select(SessionAttendance).where(
                SessionAttendance.session_id == session_id, SessionAttendance.athlete_id == athlete_id
            )
        )
    ).scalar_one_or_none()
    if row is not None:
        return row
    row = SessionAttendance(id=uuid.uuid4(), session_id=session_id, athlete_id=athlete_id, status="belum")
    db.add(row)
    try:
        async with db.begin_nested():
            await db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        row = (
            await db.execute(
                select(SessionAttendance).where(
                    SessionAttendance.session_id == session_id, SessionAttendance.athlete_id == athlete_id
                )
            )
        ).scalar_one()
    return row


async def _materials_title_map(db: AsyncSession, plan_session_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    """plan_session_id -> its material names joined (design \"Materi:\" line).

    There is no separate title/fokus text field on a plan session (models/
    plan.py) to key off instead — the material names it lists are the
    closest equivalent and are reused here, same as the coach-side session
    detail already does for its own materials list.
    """
    if not plan_session_ids:
        return {}
    items = (
        await db.execute(
            select(PlanItem).where(PlanItem.session_id.in_(plan_session_ids)).order_by(PlanItem.position)
        )
    ).scalars().all()
    material_ids = {i.material_id for i in items}
    names = (
        dict(
            (
                await db.execute(
                    select(CurriculumMaterial.id, CurriculumMaterial.name).where(CurriculumMaterial.id.in_(material_ids))
                )
            ).all()
        )
        if material_ids
        else {}
    )
    by_plan: dict[uuid.UUID, list[str]] = {}
    for i in items:
        by_plan.setdefault(i.session_id, []).append(names.get(i.material_id, "?"))
    return {pid: ", ".join(ns) for pid, ns in by_plan.items()}


def _my_status(att: SessionAttendance | None) -> str:
    """Attendance wins over RSVP once the coach has recorded it (owner
    decision 4): hadir/telat/alpa/izin always show as-is; only \"belum\" (or
    no row at all yet) falls back to the family's own RSVP flag."""
    if att is None:
        return "none"
    if att.status in ("hadir", "telat", "alpa", "izin"):
        return att.status
    return "konfirmasi" if att.rsvp_confirmed else "none"


def _schedule_item_out(
    session: TrainingSession, athlete_id: uuid.UUID, att: SessionAttendance | None,
    coach_names: list[str], materials_title: str | None, now_local,
) -> ScheduleItemOut:
    return ScheduleItemOut(
        session_id=session.id, athlete_id=athlete_id, date=session.date, start=session.start_time,
        end=session.end_time, program=session.program.name if session.program else "",
        level=session.class_level.name if session.class_level else None,
        venue=session.venue.name if session.venue else None, coaches=coach_names, status=session.status,
        materials_title=materials_title, my_status=_my_status(att),
        izin_reason=att.izin_reason if att is not None else None, can_act=_can_act(session, now_local),
    )


async def _schedule_item_for(db: AsyncSession, session: TrainingSession, athlete: Athlete) -> ScheduleItemOut:
    """Single-item version of the schedule row builder, used by the write
    endpoints (confirm/izin) to hand back the fresh state after a commit —
    `get_schedule` below uses the batched form of each of these lookups
    instead, since it builds up to 42 days x every child's sessions at once.
    """
    assigned = await sessions_service._assigned_coach_ids(db, session)
    coach_names: list[str] = []
    if assigned:
        rows = (
            await db.execute(
                select(CoachProfile.id, User.name).join(User, User.id == CoachProfile.user_id)
                .where(CoachProfile.id.in_(assigned))
            )
        ).all()
        coach_names = sorted(name for _cid, name in rows)
    materials_title = None
    if session.plan_session_id is not None:
        materials_title = (await _materials_title_map(db, {session.plan_session_id})).get(session.plan_session_id)
    att = (
        await db.execute(
            select(SessionAttendance).where(
                SessionAttendance.session_id == session.id, SessionAttendance.athlete_id == athlete.id
            )
        )
    ).scalar_one_or_none()
    return _schedule_item_out(session, athlete.id, att, coach_names, materials_title, club_now())


async def _athlete_sessions(
    db: AsyncSession, athletes: list[Athlete], d_from: date, d_to: date,
) -> dict[uuid.UUID, list[TrainingSession]]:
    """Sessions whose roster would include each athlete (same rule as
    sessions.service._roster, evaluated with the athlete's CURRENT
    program/level), within [d_from, d_to] — inactive athletes (pending/
    trial/cuti/nonaktif) get none, one query per distinct (program, level)
    pair actually present in this family, not per athlete or per session.
    """
    out: dict[uuid.UUID, list[TrainingSession]] = {a.id: [] for a in athletes}
    active = [a for a in athletes if a.status == "active"]
    if not active:
        return out
    pairs = {(a.program_id, a.level_id) for a in active}
    sessions_by_pair: dict[tuple[uuid.UUID, uuid.UUID | None], list[TrainingSession]] = {}
    for program_id, level_id in pairs:
        stmt = select(TrainingSession).where(
            TrainingSession.program_id == program_id, TrainingSession.date >= d_from, TrainingSession.date <= d_to,
        )
        stmt = stmt.where(
            TrainingSession.class_level_id.is_(None)
            if level_id is None
            else or_(TrainingSession.class_level_id.is_(None), TrainingSession.class_level_id == level_id)
        )
        rows = (await db.execute(stmt.order_by(TrainingSession.date, TrainingSession.start_time))).scalars().all()
        sessions_by_pair[(program_id, level_id)] = rows
    for a in active:
        out[a.id] = sessions_by_pair.get((a.program_id, a.level_id), [])
    return out


async def get_schedule(db: AsyncSession, user: User, d_from: date, d_to: date) -> ScheduleOut:
    if d_to < d_from:
        raise AppException("VALIDATION_ERROR", "`to` harus sama atau sesudah `from`.", 422)
    if (d_to - d_from).days > MAX_SCHEDULE_DAYS:
        raise AppException("VALIDATION_ERROR", f"Rentang maksimal {MAX_SCHEDULE_DAYS} hari.", 422)

    root = await family_root_id(db, user.id)
    athletes = await _family_athletes_ordered(db, root)

    monday = sessions_service.monday_of(d_from)
    while monday <= d_to:
        await sessions_service.ensure_week(db, monday)
        monday += timedelta(days=7)

    sessions_map = await _athlete_sessions(db, athletes, d_from, d_to)
    uniq_sessions = list({s.id: s for sessions in sessions_map.values() for s in sessions}.values())

    assigned_map = await sessions_service._assigned_coach_ids_bulk(db, uniq_sessions)
    coach_ids = set().union(*assigned_map.values()) if assigned_map else set()
    coach_names_by_id: dict[uuid.UUID, str] = {}
    if coach_ids:
        rows = (
            await db.execute(
                select(CoachProfile.id, User.name).join(User, User.id == CoachProfile.user_id)
                .where(CoachProfile.id.in_(coach_ids))
            )
        ).all()
        coach_names_by_id = dict(rows)

    session_ids = {s.id for s in uniq_sessions}
    athlete_ids = [a.id for a in athletes]
    att_rows = (
        await db.execute(
            select(SessionAttendance).where(
                SessionAttendance.session_id.in_(session_ids), SessionAttendance.athlete_id.in_(athlete_ids),
            )
        )
    ).scalars().all() if session_ids else []
    att_by_pair = {(r.session_id, r.athlete_id): r for r in att_rows}

    plan_session_ids = {s.plan_session_id for s in uniq_sessions if s.plan_session_id is not None}
    materials_title_by_plan = await _materials_title_map(db, plan_session_ids)

    now_local = club_now()

    athletes_out = [
        ScheduleAthleteOut(
            athlete_id=a.id, name=a.name, initials=initials(a.name),
            program=a.program.name if a.program else "", level=a.level.name if a.level else None,
        )
        for a in athletes
    ]

    sessions_out: list[ScheduleItemOut] = []
    items_by_athlete: dict[uuid.UUID, list[ScheduleItemOut]] = {}
    for a in athletes:
        for s in sessions_map.get(a.id, []):
            coach_names = sorted(coach_names_by_id.get(cid, "?") for cid in assigned_map.get(s.id, set()))
            materials_title = materials_title_by_plan.get(s.plan_session_id) if s.plan_session_id else None
            item = _schedule_item_out(
                s, a.id, att_by_pair.get((s.id, a.id)), coach_names, materials_title, now_local,
            )
            sessions_out.append(item)
            items_by_athlete.setdefault(a.id, []).append(item)

    next_out: list[NextSessionOut] = []
    for a in athletes:
        upcoming = sorted(
            (
                it for it in items_by_athlete.get(a.id, [])
                if it.status != "diliburkan"
                and datetime.combine(it.date, it.start, tzinfo=sessions_service.CLUB_TZ) >= now_local
            ),
            key=lambda it: (it.date, it.start),
        )
        next_out.append(NextSessionOut(athlete_id=a.id, session_id=upcoming[0].session_id if upcoming else None))

    return ScheduleOut(athletes=athletes_out, sessions=sessions_out, next_session=next_out)


async def _notify_coaches_izin(db: AsyncSession, session: TrainingSession, athlete: Athlete, *, cancelled: bool) -> None:
    assigned = await sessions_service._assigned_coach_ids(db, session)
    if not assigned:
        return
    user_ids = (await db.execute(select(CoachProfile.user_id).where(CoachProfile.id.in_(assigned)))).scalars().all()
    level_name = session.class_level.name if session.class_level else "Semua level"
    when = f"{session.date:%d-%m-%Y} {session.start_time:%H:%M}"
    label = "Izin dibatalkan" if cancelled else "Izin"
    message = f"{label}: {athlete.name} · {level_name} ({when})"
    for uid in user_ids:
        db.add(Notification(
            id=uuid.uuid4(), user_id=uid, title=label, message=message[:500], type="info",
            link=f"/sesi-latihan?sesi={session.id}",
        ))


async def confirm_attendance(db: AsyncSession, user: User, athlete_id: uuid.UUID, session_id: uuid.UUID) -> ScheduleItemOut:
    athlete = await _own_athlete(db, user, athlete_id)
    session = await _schedule_session_for_athlete(db, athlete, session_id)
    if not _can_act(session, club_now()):
        raise _started_error()
    att = await _get_or_create_attendance(db, session.id, athlete.id)
    att.rsvp_confirmed = True
    await db.commit()
    return await _schedule_item_for(db, session, athlete)


async def cancel_confirm(db: AsyncSession, user: User, athlete_id: uuid.UUID, session_id: uuid.UUID) -> ScheduleItemOut:
    athlete = await _own_athlete(db, user, athlete_id)
    session = await _schedule_session_for_athlete(db, athlete, session_id)
    if not _can_act(session, club_now()):
        raise _started_error()
    att = await _get_or_create_attendance(db, session.id, athlete.id)
    att.rsvp_confirmed = False
    await db.commit()
    return await _schedule_item_for(db, session, athlete)


async def submit_izin(
    db: AsyncSession, user: User, athlete_id: uuid.UUID, session_id: uuid.UUID, reason: str, note: str | None,
) -> ScheduleItemOut:
    athlete = await _own_athlete(db, user, athlete_id)
    session = await _schedule_session_for_athlete(db, athlete, session_id)
    if not _can_act(session, club_now()):
        raise _started_error()
    att = await _get_or_create_attendance(db, session.id, athlete.id)
    if att.status in ("hadir", "telat", "alpa") or (att.status == "izin" and not att.izin_by_family):
        # Coach-recorded statuses (hadir/telat/alpa, or a coach's own izin)
        # can never be overwritten by the family (contract).
        raise AppException("ATTENDANCE_RECORDED", "Status kehadiran sudah dicatat coach.", 409)
    label = IZIN_REASON_LABELS[reason]
    note_clean = note.strip() if note else ""
    att.status = "izin"
    att.izin_reason = (f"{label}: {note_clean}" if note_clean else label)[:300]
    att.izin_by_family = True
    att.rsvp_confirmed = False
    att.checked_in_at = _now_naive()
    att.checked_in_by = user.id
    await _notify_coaches_izin(db, session, athlete, cancelled=False)
    await db.commit()
    return await _schedule_item_for(db, session, athlete)


async def cancel_izin(db: AsyncSession, user: User, athlete_id: uuid.UUID, session_id: uuid.UUID) -> ScheduleItemOut:
    athlete = await _own_athlete(db, user, athlete_id)
    session = await _schedule_session_for_athlete(db, athlete, session_id)
    if not _can_act(session, club_now()):
        raise _started_error()
    att = await _get_or_create_attendance(db, session.id, athlete.id)
    if att.status != "izin" or not att.izin_by_family:
        raise AppException("CANNOT_CANCEL", "Izin ini tidak bisa dibatalkan.", 409)
    att.status = "belum"
    att.izin_reason = None
    att.izin_by_family = False
    att.checked_in_at = None
    att.checked_in_by = None
    await _notify_coaches_izin(db, session, athlete, cancelled=True)
    await db.commit()
    return await _schedule_item_for(db, session, athlete)


def _month_start(d: date) -> date:
    return d.replace(day=1)


async def get_attendance(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> AttendanceOut:
    """Last 3 calendar months (WIB), kontrak jadwal-latihan.md: hadir
    (hadir+telat), izin, alpa; total/pct exclude izin AND future/open
    sessions (only TrainingSession.status == \"terkirim\" counts — this also
    excludes diliburkan for free, since a session is never both terkirim and
    diliburkan, same filter as members/service.py::attendance_pct_map).
    """
    athlete = await _own_athlete(db, user, athlete_id)
    today = club_today()
    window_start = _month_start(today)
    for _ in range(2):  # first day of the month, 2 calendar months back
        window_start = _month_start(window_start - timedelta(days=1))

    rows = (
        await db.execute(
            select(SessionAttendance, TrainingSession)
            .join(TrainingSession, TrainingSession.id == SessionAttendance.session_id)
            .where(
                SessionAttendance.athlete_id == athlete.id, TrainingSession.status == "terkirim",
                TrainingSession.date >= window_start, TrainingSession.date <= today,
                SessionAttendance.status.in_(("hadir", "telat", "izin", "alpa")),
            )
            .order_by(TrainingSession.date.desc(), TrainingSession.start_time.desc())
        )
    ).all()

    hadir = izin = alpa = 0
    per_month: dict[date, dict[str, int]] = {}
    recent: list[AttendanceRecentOut] = []
    for att, session in rows:
        bucket = per_month.setdefault(_month_start(session.date), {"hadir": 0, "izin": 0, "alpa": 0})
        if att.status in ("hadir", "telat"):
            hadir += 1
            bucket["hadir"] += 1
        elif att.status == "izin":
            izin += 1
            bucket["izin"] += 1
        elif att.status == "alpa":
            alpa += 1
            bucket["alpa"] += 1
        if len(recent) < 20:
            recent.append(AttendanceRecentOut(
                session_id=session.id, date=session.date, status=att.status, izin_reason=att.izin_reason,
            ))

    total = hadir + alpa
    pct = round(hadir / total * 100) if total else None
    per_month_out = []
    for month_key in sorted(per_month, reverse=True):
        b = per_month[month_key]
        m_total = b["hadir"] + b["alpa"]
        per_month_out.append(AttendanceMonthOut(
            month=month_key, hadir=b["hadir"], izin=b["izin"], alpa=b["alpa"], total=m_total,
            pct=round(b["hadir"] / m_total * 100) if m_total else None,
        ))

    return AttendanceOut(
        hadir=hadir, izin=izin, alpa=alpa, total=total, pct=pct,
        meets_level_req=pct is not None and pct >= 80, per_month=per_month_out, recent=recent,
    )
