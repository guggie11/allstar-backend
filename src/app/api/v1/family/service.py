"""Profil anak, Tahap 1 (desain v6, papan 3.8 / 3.8b): service layer.

Ownership goes through one helper, `_own_athlete`: an account only ever sees
its own, already-sent athletes. Tahap 2 will swap this single helper for the
father/mother family check — nothing else here should duplicate the check.
"""
import uuid
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.registration.service import age_on, club_today
from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.models.family import (
    MAX_CONTACTS_PER_ATHLETE,
    AthleteContact,
    AthleteInjury,
    AthleteProfile,
)
from app.models.notification import Notification
from app.models.rbac import Role, UserRole
from app.models.registration import Athlete, RegistrantProfile, RegistrationConsent
from app.models.user import User
from app.schemas.family import (
    SECTION_SCHEMAS,
    AccountHolderOut,
    AthleteDetailOut,
    AthleteSummaryOut,
    ConsentIn,
    ConsentItem,
    ConsentsOut,
    ContactIn,
    ContactOut,
    DocumentOut,
    GearOut,
    GeneralOut,
    HealthOut,
    InjuryIn,
    InjuryOut,
    ProgramRef,
    SchoolOut,
)

#: Tahap 1 static document list (contract §Backend GET /family/athletes/{id}).
_DOCUMENTS = [
    {"key": "birth_cert", "label": "Akta kelahiran", "status": "missing", "required": True},
    {"key": "health_letter", "label": "Surat keterangan sehat", "status": "missing", "required": True},
    {"key": "photo", "label": "Pas foto", "status": "missing", "required": False},
]


def _not_found() -> AppException:
    return AppException("ATHLETE_NOT_FOUND", "Data anak tidak ditemukan", 404)


async def _own_athlete(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> Athlete:
    """The single ownership check (contract §Backend): the caller's own, non-draft athlete."""
    athlete = await db.get(Athlete, athlete_id)
    if athlete is None or athlete.account_id != user.id or athlete.status == "draft":
        raise _not_found()
    return athlete


async def _own_athlete_for_update(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> Athlete:
    """Same check as `_own_athlete`, but with the row locked until commit.

    Used where a concurrent write on the SAME athlete must serialize (the
    6-contact cap in `add_contact`): without the lock, two requests can both
    count 5 existing contacts, both decide there is room, and both insert a
    7th before either commits.
    """
    athlete = (
        await db.execute(select(Athlete).where(Athlete.id == athlete_id).with_for_update())
    ).scalar_one_or_none()
    if athlete is None or athlete.account_id != user.id or athlete.status == "draft":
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


def _updated_by_role(updated_by: uuid.UUID | None, account_id: uuid.UUID) -> str | None:
    if updated_by is None:
        return None
    return "parent" if updated_by == account_id else "admin"


def _summary(a: Athlete, today: date) -> AthleteSummaryOut:
    return AthleteSummaryOut(
        id=a.id, is_self=a.is_self, name=a.name, first_name=first_name(a.name), initials=initials(a.name),
        reg_no=a.reg_no, status=a.status, program=ProgramRef(id=a.program_id, name=a.program.name if a.program else ""),
        submitted_at=a.submitted_at, age=age_on(a.birth_date, today),
    )


async def list_family_athletes(db: AsyncSession, user: User) -> list[AthleteSummaryOut]:
    rows = (
        await db.execute(
            select(Athlete).where(Athlete.account_id == user.id, Athlete.status != "draft")
            .order_by(Athlete.created_at, Athlete.name)
        )
    ).scalars().all()
    today = club_today()
    return [_summary(a, today) for a in rows]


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


async def get_athlete_detail(db: AsyncSession, user: User, athlete_id: uuid.UUID) -> AthleteDetailOut:
    athlete = await _own_athlete(db, user, athlete_id)
    profile = await _get_or_create_profile(db, athlete_id)
    account_profile = await db.get(RegistrantProfile, athlete.account_id)
    account_user = await db.get(User, athlete.account_id)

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
        updated_by_role=role(profile.general_updated_by, athlete.account_id),
    )
    school = None
    if not athlete.is_self:
        school = SchoolOut(
            school_name=profile.school_name, school_grade=profile.school_grade,
            school_pickup=profile.school_pickup, school_note=profile.school_note,
            updated_at=profile.school_updated_at,
            updated_by_role=role(profile.school_updated_by, athlete.account_id),
        )
    health = HealthOut(
        blood_type=profile.blood_type, medication_carried=profile.medication_carried,
        routine_medication=profile.routine_medication, doctor=profile.doctor, insurance=profile.insurance,
        coach_message=profile.coach_message, allergy=athlete.allergy, health_condition=athlete.health_condition,
        height_cm=None, weight_kg=None, updated_at=profile.health_updated_at,
        updated_by_role=role(profile.health_updated_by, athlete.account_id),
    )
    gear = GearOut(
        shoe=profile.shoe, helmet=profile.helmet, protector=profile.protector, jersey=profile.jersey,
        registration_gear=athlete.gear, updated_at=profile.gear_updated_at,
        updated_by_role=role(profile.gear_updated_by, athlete.account_id),
    )

    return AthleteDetailOut(
        **_summary(athlete, today).model_dump(),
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
        documents=[DocumentOut(**d) for d in _DOCUMENTS],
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
