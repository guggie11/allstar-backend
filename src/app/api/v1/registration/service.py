"""Self-service registration: accounts, athletes, sending (design v4 board 09)."""
import re
import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import exceptions as exc
from app.core.config import settings
from app.core.exceptions import AppException
from app.core.security import hash_password, sha256_hex
from app.models.rbac import Role, UserRole
from app.models.registration import (
    REQUIRED_CONSENTS,
    Athlete,
    RegistrantProfile,
    RegistrationConsent,
)
from app.models.training import ClassLevel, Program, Venue
from app.models.user import EmailVerification, User
from app.schemas.registration import AccountCreate, AccountUpdate, AthleteIn, AthleteOut, SubmitIn

CLUB_TZ = ZoneInfo("Asia/Jakarta")
DAYS = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
MIN_AGE = 4
MAX_AGE = 70  # only reachable on the adult path now
ADULT = 18
ROLE_FOR_KIND = {"parent": "parent", "self": "athlete"}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def club_today() -> date:
    """The date in Bandung: an age or a REG month turns over at local midnight."""
    return datetime.now(CLUB_TZ).date()


def age_on(birth: date, today: date) -> int:
    years = today.year - birth.year
    if (today.month, today.day) < (birth.month, birth.day):
        years -= 1
    return years


def age_category(age: int) -> str:
    """Example bands from the design; the club may still move them."""
    if age <= 6:
        return "Usia dini"
    if age <= 9:
        return "Anak"
    if age <= 12:
        return "Pra-remaja"
    if age <= 17:
        return "Remaja"
    return "Dewasa"


def _not_found() -> AppException:
    return AppException("REGISTRATION_NOT_FOUND", "Data pendaftaran tidak ditemukan", 404)


# ── Programs ────────────────────────────────────────────────────────────────

def _hhmm(t) -> str:
    return t.strftime("%H.%M")


def _level_group(names: list[str]) -> str:
    """'Canopus 1', 'Canopus 2', 'Sirius' -> 'Canopus & Sirius' (as the design writes it)."""
    bases: list[str] = []
    for name in names:
        base = re.sub(r"\s+\d+$", "", name)
        if base not in bases:
            bases.append(base)
    return bases[0] if len(bases) == 1 else ", ".join(bases[:-1]) + " & " + bases[-1]


def _day_list(days: list[int]) -> str:
    names = [DAYS[d] for d in sorted(days)]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]


def schedule_text(program: Program, venues: dict[uuid.UUID, str], levels: dict[uuid.UUID, tuple[int, str]]) -> str:
    """'Sabtu & Minggu · Swift 10.00–12.00, Canopus & Sirius 10.00–14.00 · Lucky Square Lt. 5'.

    One part per set of days and place; within it one time per group of
    classes (a slot without a class meets with all of them).
    """
    # (start, end, venue) -> days, and the classes meeting then
    times: dict[tuple, dict] = {}
    for slot in program.slots:
        venue = venues.get(slot.venue_id) if slot.venue_id else None
        t = times.setdefault((slot.start_time, slot.end_time, venue), {"days": set(), "levels": set()})
        t["days"].add(slot.weekday)
        t["levels"].add(slot.class_level_id)
    if not times:
        return "Jadwal disepakati bersama coach" if program.kind == "private" else "Jadwal diumumkan"

    places: dict[tuple, list] = defaultdict(list)
    for (start, end, venue), t in times.items():
        places[(frozenset(t["days"]), venue)].append((start, end, t["levels"]))

    parts = []
    for (days, venue), entries in sorted(places.items(), key=lambda kv: (min(kv[0][0]), kv[0][1] or "")):
        def order(entry):
            known = [levels[i][0] for i in entry[2] if i in levels]
            return (min(known) if known else -1, entry[0])

        shown = []
        for start, end, ids in sorted(entries, key=order):
            when = f"{_hhmm(start)}–{_hhmm(end)}"
            if None in ids or not ids:
                shown.append(when)
            else:
                names = [levels[i][1] for i in sorted((i for i in ids if i in levels), key=lambda i: levels[i][0])]
                shown.append(f"{_level_group(names)} {when}" if names else when)
        parts.append(" · ".join(x for x in (_day_list(list(days)), ", ".join(shown), venue) if x))
    return "; ".join(parts)


async def list_programs(db: AsyncSession) -> list[dict]:
    programs = (
        await db.execute(select(Program).where(Program.is_active.is_(True)).order_by(Program.order_index, Program.name))
    ).scalars().all()
    venues = {v.id: v.name for v in (await db.execute(select(Venue))).scalars().all()}
    levels = {lv.id: (lv.order_index, lv.name) for lv in (await db.execute(select(ClassLevel))).scalars().all()}
    return [
        {"id": p.id, "name": p.name, "kind": p.kind, "schedule": schedule_text(p, venues, levels)}
        for p in programs
    ]


async def _active_program(db: AsyncSession, program_id: uuid.UUID) -> Program:
    program = await db.get(Program, program_id)
    if program is None or not program.is_active:
        raise AppException("REGISTRATION_PROGRAM_INVALID", "Program tidak tersedia. Pilih program lain.", 422)
    return program


# ── Account ─────────────────────────────────────────────────────────────────

async def registrant_role(db: AsyncSession, kind: str) -> Role:
    """The role a new registrant gets: Orang tua / wali, or Atlet."""
    role = (await db.execute(
        select(Role).where(Role.slug == ROLE_FOR_KIND[kind], Role.is_active.is_(True))
    )).scalar_one_or_none()
    if role is None:
        # The seed creates both roles at start-up. Missing or switched off, the
        # account would hold no working role and be unusable.
        raise AppException("REGISTRATION_UNAVAILABLE", "Pendaftaran belum siap. Coba lagi nanti.", 503)
    return role


async def create_account(db: AsyncSession, body: AccountCreate) -> tuple[User, str]:
    """A new, active but unverified account with its profile and role.

    Returns the user and the raw email-verification token.
    """
    email = body.email.strip().lower()
    taken = await db.execute(select(User.id).where(func.lower(User.email) == email))
    if taken.first() is not None:
        raise exc.auth_email_already_exists()

    role = await registrant_role(db, body.kind)

    user = User(
        id=uuid.uuid4(),
        name=body.name,
        email=email,
        password_hash=hash_password(body.password),
        # active, not pending: "pending" means "invited by an admin" (Google
        # sign-in activates those). Verification is tracked by is_verified.
        status="active",
        is_verified=False,
    )
    db.add(user)
    await db.flush()
    db.add(RegistrantProfile(user_id=user.id, kind=body.kind, phone=body.phone, relation=body.relation))
    db.add(UserRole(user_id=user.id, role_id=role.id))

    import os

    raw = os.urandom(32).hex()
    db.add(EmailVerification(
        id=uuid.uuid4(), user_id=user.id, token_hash=sha256_hex(raw), expires_at=_now() + timedelta(hours=24)
    ))
    try:
        await db.commit()
    except IntegrityError:
        # Two sign-ups with the same address at once: the unique email wins.
        await db.rollback()
        raise exc.auth_email_already_exists() from None
    await db.refresh(user)
    return user, raw


async def get_profile(db: AsyncSession, user_id: uuid.UUID) -> RegistrantProfile:
    profile = await db.get(RegistrantProfile, user_id)
    if profile is None:
        raise _not_found()
    return profile


async def update_account(db: AsyncSession, user_id: uuid.UUID, body: AccountUpdate) -> None:
    profile = await get_profile(db, user_id)
    user = await db.get(User, user_id)
    if body.name is not None:
        user.name = body.name
    if body.phone is not None:
        profile.phone = body.phone
    if body.relation is not None and profile.kind == "parent":
        profile.relation = body.relation
    await db.commit()


# ── Athletes ────────────────────────────────────────────────────────────────

def athlete_out(a: Athlete, today: date | None = None) -> AthleteOut:
    age = age_on(a.birth_date, today or club_today())
    return AthleteOut(
        id=a.id, is_self=a.is_self, name=a.name, birth_date=a.birth_date, age=age, age_category=age_category(age),
        sex=a.sex, experience=a.experience, previous_club=a.previous_club, gear=a.gear,
        health_condition=a.health_condition, allergy=a.allergy, injury=a.injury,
        emergency_same_as_account=a.emergency_same_as_account, emergency_name=a.emergency_name,
        emergency_phone=a.emergency_phone, program_id=a.program_id,
        program_name=a.program.name if a.program else "", status=a.status, reg_no=a.reg_no,
        submitted_at=a.submitted_at, media_consent=a.media_consent,
    )


async def list_athletes(db: AsyncSession, user_id: uuid.UUID) -> list[Athlete]:
    return list((
        await db.execute(
            select(Athlete).where(Athlete.account_id == user_id).order_by(Athlete.created_at, Athlete.name)
        )
    ).scalars().all())


def _check_age(birth: date, kind: str) -> None:
    age = age_on(birth, club_today())
    if age < MIN_AGE:
        raise AppException("REGISTRATION_TOO_YOUNG", f"Usia minimal {MIN_AGE} tahun.", 422)
    if age > MAX_AGE:
        raise AppException("REGISTRATION_BIRTH_DATE", "Periksa lagi tanggal lahir.", 422)
    if kind == "self" and age < ADULT:
        raise AppException(
            "REGISTRATION_NOT_ADULT", "Atlet di bawah 18 tahun didaftarkan oleh orang tua.", 422
        )
    if kind == "parent" and age >= ADULT:
        # Owner decision: adults register themselves, with their own
        # emergency contact, one athlete per account.
        raise AppException(
            "REGISTRATION_ADULT_SELF",
            "Atlet 18 tahun ke atas mendaftar sendiri lewat pilihan \"untuk diri sendiri\".",
            422,
        )


def _apply(a: Athlete, body: AthleteIn) -> None:
    for field in (
        "name", "birth_date", "sex", "experience", "previous_club", "gear", "health_condition", "allergy",
        "injury", "emergency_same_as_account", "emergency_name", "emergency_phone", "program_id",
    ):
        setattr(a, field, getattr(body, field))


async def add_athlete(db: AsyncSession, user_id: uuid.UUID, body: AthleteIn) -> Athlete:
    profile = await get_profile(db, user_id)
    if profile.kind == "self":
        if (await list_athletes(db, user_id)):
            raise AppException("REGISTRATION_SELF_ONLY", "Akun ini mendaftarkan diri sendiri saja.", 409)
        if body.emergency_same_as_account:
            # An adult's emergency contact cannot be the adult themself.
            raise AppException("REGISTRATION_EMERGENCY_REQUIRED", "Isi nama dan nomor kontak darurat.", 422)
    _check_age(body.birth_date, profile.kind)
    await _active_program(db, body.program_id)
    athlete = Athlete(id=uuid.uuid4(), account_id=user_id, is_self=profile.kind == "self")
    _apply(athlete, body)
    db.add(athlete)
    await db.commit()
    return await _reload(db, athlete.id)


async def _own_draft(db: AsyncSession, user_id: uuid.UUID, athlete_id: uuid.UUID) -> Athlete:
    athlete = await db.get(Athlete, athlete_id)
    # Someone else's athlete is reported as missing, not as forbidden.
    if athlete is None or athlete.account_id != user_id:
        raise _not_found()
    if athlete.status != "draft":
        raise AppException(
            "REGISTRATION_ALREADY_SENT",
            "Pendaftaran ini sudah dikirim. Hubungi admin untuk mengubah datanya.",
            409,
        )
    return athlete


async def update_athlete(db: AsyncSession, user_id: uuid.UUID, athlete_id: uuid.UUID, body: AthleteIn) -> Athlete:
    profile = await get_profile(db, user_id)
    athlete = await _own_draft(db, user_id, athlete_id)
    if profile.kind == "self" and body.emergency_same_as_account:
        raise AppException("REGISTRATION_EMERGENCY_REQUIRED", "Isi nama dan nomor kontak darurat.", 422)
    _check_age(body.birth_date, profile.kind)
    await _active_program(db, body.program_id)
    _apply(athlete, body)
    await db.commit()
    return await _reload(db, athlete.id)


async def delete_athlete(db: AsyncSession, user_id: uuid.UUID, athlete_id: uuid.UUID) -> None:
    athlete = await _own_draft(db, user_id, athlete_id)
    await db.delete(athlete)
    await db.commit()


async def _reload(db: AsyncSession, athlete_id: uuid.UUID) -> Athlete:
    return (
        await db.execute(
            select(Athlete).where(Athlete.id == athlete_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


# ── Sending ─────────────────────────────────────────────────────────────────

async def _next_numbers(db: AsyncSession, count: int, today: date) -> list[str]:
    prefix = f"REG-{today:%y%m}-"
    taken = (await db.execute(select(Athlete.reg_no).where(Athlete.reg_no.like(f"{prefix}%")))).scalars().all()
    # Read the numbers, not max() of the strings: 10000 sorts before 9999, and
    # a number typed in by hand in another shape must not stop everyone else.
    seq = [int(n[len(prefix):]) for n in taken if n[len(prefix):].isdigit()]
    start = max(seq, default=0) + 1
    return [f"{prefix}{n:04d}" for n in range(start, start + count)]


async def submit(db: AsyncSession, user: User, body: SubmitIn) -> list[Athlete]:
    """Send every draft of the account: REG numbers, status pending, consents recorded."""
    await get_profile(db, user.id)
    if not user.is_verified:
        raise AppException(
            "REGISTRATION_EMAIL_UNVERIFIED",
            "Verifikasi email dulu sebelum mengirim pendaftaran.",
            403,
        )
    missing = [k for k in REQUIRED_CONSENTS if not getattr(body, k)]
    if missing:
        raise AppException("REGISTRATION_CONSENT_REQUIRED", "Centang ketiga persetujuan wajib untuk melanjutkan.", 422)

    for attempt in range(3):
        drafts = [a for a in await list_athletes(db, user.id) if a.status == "draft"]
        if not drafts:
            raise AppException("REGISTRATION_NOTHING_TO_SEND", "Belum ada data untuk dikirim.", 422)
        today = club_today()
        for a in drafts:
            # Ages and programs are checked again: a draft can sit for weeks.
            _check_age(a.birth_date, "self" if a.is_self else "parent")
            await _active_program(db, a.program_id)
        now = _now()
        for a, number in zip(drafts, await _next_numbers(db, len(drafts), today), strict=True):
            a.reg_no = number
            a.status = "pending"
            a.submitted_at = now
            a.media_consent = body.media
            for kind in ("rules", "risk", "data", "media"):
                db.add(RegistrationConsent(
                    id=uuid.uuid4(), athlete_id=a.id, kind=kind, granted=getattr(body, kind),
                    terms_version=settings.REGISTRATION_TERMS_VERSION, given_by=user.id, given_at=now,
                ))
        try:
            await db.commit()
        except IntegrityError:
            # Another account took the same REG number at the same moment.
            await db.rollback()
            if attempt == 2:
                raise
            continue
        return [await _reload(db, a.id) for a in drafts]
    raise AssertionError("unreachable")
