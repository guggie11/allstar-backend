"""Self-service registration: accounts, athletes, sending (design v4 board 09)."""
import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import exceptions as exc
from app.core.config import settings
from app.core.database import is_unique_violation
from app.core.exceptions import AppException
from app.core.security import hash_password, sha256_hex
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumCategory, CurriculumMaterial
from app.models.family import AthleteContact, FamilyInvitation
from app.models.notification import Notification
from app.models.rbac import Role, UserRole
from app.models.registration import (
    REQUIRED_CONSENTS,
    REVIEW_CHECK_KEYS,
    Athlete,
    RegistrantProfile,
    RegistrationAssessment,
    RegistrationAssessmentScore,
    RegistrationConsent,
    TrialSession,
)
from app.models.training import ClassLevel, Program, ProgramSlot, TrainingTier, Venue
from app.models.user import EmailVerification, User
from app.schemas.registration import (
    AccountCreate,
    AccountUpdate,
    AdminRegistrationDetail,
    AdminRegistrationItem,
    AdminRegistrationList,
    AssessmentIn,
    AssessmentMaterialOut,
    AssessmentOut,
    AssessmentScoreOut,
    AthleteIn,
    AthleteOut,
    AttendanceIn,
    CapacityIn,
    ChecksIn,
    ChecksOut,
    CoachOut,
    CoachRef,
    Counts,
    DecisionIn,
    DecisionOut,
    DisciplineRef,
    FamilyAdminOut,
    FamilyInvitationAdminOut,
    FamilyMemberAdminOut,
    FirstSessionOut,
    LevelOut,
    LevelRef,
    ListTrialOut,
    ParentDecisionOut,
    ParentRef,
    ParentReportOut,
    ParentReportScoreOut,
    ParentTrialOut,
    PlacementOptionOut,
    PlacementOut,
    ProgramRef,
    RejectIn,
    ReportCalledIn,
    ScheduleIn,
    SubmitIn,
    TierRef,
    TrialContactIn,
    TrialDetailOut,
    TrialSessionCreate,
    TrialSlotItem,
    VenueOut,
)

CLUB_TZ = ZoneInfo("Asia/Jakarta")
DAYS = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
MIN_AGE = 4
MAX_AGE = 70  # only reachable on the adult path now
ADULT = 18
ROLE_FOR_KIND = {"parent": "parent", "self": "athlete"}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def club_now() -> datetime:
    """The time in Bandung (aware). One place to read the clock, so tests can fix it."""
    return datetime.now(CLUB_TZ)


def club_today() -> date:
    """The date in Bandung: an age or a REG month turns over at local midnight."""
    return club_now().date()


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


def schedule_text(program: Program, venues: dict[uuid.UUID, str]) -> str:
    """'Sabtu & Minggu · 10.00–14.00 · Lucky Square Lt. 5', one part per distinct time and place."""
    groups: dict[tuple, list[int]] = defaultdict(list)
    for slot in program.slots:
        key = (slot.start_time, slot.end_time, venues.get(slot.venue_id) if slot.venue_id else None)
        if slot.weekday not in groups[key]:
            groups[key].append(slot.weekday)
    if not groups:
        return "Jadwal disepakati bersama coach" if program.kind == "private" else "Jadwal diumumkan"
    parts = []
    for (start, end, venue), days in sorted(groups.items(), key=lambda kv: (min(kv[1]), kv[0][0])):
        names = [DAYS[d] for d in sorted(days)]
        when = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]
        parts.append(" · ".join(x for x in (when, f"{_hhmm(start)}–{_hhmm(end)}", venue) if x))
    return "; ".join(parts)


async def list_programs(db: AsyncSession) -> list[dict]:
    programs = (
        await db.execute(select(Program).where(Program.is_active.is_(True)).order_by(Program.order_index, Program.name))
    ).scalars().all()
    venues = {v.id: v.name for v in (await db.execute(select(Venue))).scalars().all()}
    return [
        {"id": p.id, "name": p.name, "kind": p.kind, "schedule": schedule_text(p, venues)}
        for p in programs
    ]


async def _active_program(db: AsyncSession, program_id: uuid.UUID) -> Program:
    program = await db.get(Program, program_id)
    if program is None or not program.is_active:
        raise AppException("REGISTRATION_PROGRAM_INVALID", "Program tidak tersedia. Pilih program lain.", 422)
    return program


async def _check_former_level(db: AsyncSession, body: AthleteIn) -> None:
    """Daftar §Owner decision 3: former_level_id must be an active class level."""
    if body.former_level_id is None:
        return
    level = await db.get(ClassLevel, body.former_level_id)
    if level is None or not level.is_active:
        raise AppException("REGISTRATION_LEVEL_INVALID", "Level terakhir tidak ditemukan atau tidak aktif.", 422)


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


async def family_root_id(db: AsyncSession, user_id: uuid.UUID) -> uuid.UUID:
    """The account a family's children belong to (Keluarga & akses §Model data).

    The one helper every `athletes.account_id` comparison in registration and
    family must go through: the owner account's own id, or — for a second
    linked parent — the owner it is linked to via `family_owner_id`.
    """
    profile = await db.get(RegistrantProfile, user_id)
    return profile.family_owner_id if profile and profile.family_owner_id else user_id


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

def session_schedule(sess: TrialSession, venues: dict[uuid.UUID, str]) -> tuple[time, time, str | None]:
    """The hours and venue of one trial session, slot program or slot khusus alike.

    (pendaftaran-slot-khusus.md §Model jam/tempat satu sesi) The single place
    every caller — the admin list, the admin detail, /registration/me and the
    schedule email — reads a session's time and place, so a slot khusus shows
    correctly everywhere instead of each call site re-deriving it.
    """
    if sess.program_slot_id is not None:
        slot = sess.program_slot
        return slot.start_time, slot.end_time, (venues.get(slot.venue_id) if slot.venue_id else None)
    return sess.start_time, sess.end_time, venues.get(sess.venue_id)


def _score_dicts(assessment: "RegistrationAssessment") -> list[ParentReportScoreOut]:
    return [
        ParentReportScoreOut(name=s.material_name, tier_name=s.tier_name, score=s.score) for s in assessment.scores
    ]


def _parent_first_session(a: Athlete, venues: dict[uuid.UUID, str]) -> FirstSessionOut | None:
    if a.first_session_date is None:
        return None
    if a.first_slot_id is not None and a.first_slot is not None:
        slot = a.first_slot
        return FirstSessionOut(
            date=a.first_session_date, start=slot.start_time, end=slot.end_time,
            venue=venues.get(slot.venue_id) if slot.venue_id else None,
        )
    return None


def parent_report_out(a: Athlete, venues: dict[uuid.UUID, str] | None = None) -> ParentReportOut | None:
    """registration/me athletes[].report — only once report_published_at is set."""
    if a.report_published_at is None:
        return None
    venues = venues or {}
    if a.decision == "terima" or (a.status in ("active", "cuti", "nonaktif")):
        scores = _score_dicts(a.assessment) if a.assessment else []
        return ParentReportOut(
            result="diterima", level=a.level.name if a.level else None,
            program=a.program.name if a.program else None,
            first_session=_parent_first_session(a, venues),
            coach_name=a.assessment.coach_name if a.assessment else None,
            scores=scores, note=a.assessment.note if a.assessment else None, reason=None, advice=None,
        )
    return ParentReportOut(
        result="ditolak", level=None, program=None, first_session=None, coach_name=None, scores=[],
        note=None, reason=a.decision_reason, advice=a.decision_note,
    )


def athlete_out(a: Athlete, today: date | None = None, venues: dict[uuid.UUID, str] | None = None) -> AthleteOut:
    age = age_on(a.birth_date, today or club_today())
    stage = stage_of(a)
    trial = None
    if stage in ("jadwal", "asesmen") and a.trial_session is not None:
        sess = a.trial_session
        start, end, venue = session_schedule(sess, venues or {})
        trial = ParentTrialOut(
            date=sess.date, start=start, end=end, venue=venue,
            coach_name=a.trial_coach.user.name if a.trial_coach and a.trial_coach.user else None,
        )
    decision = None
    if a.status == "declined":
        decision = ParentDecisionOut(reason=a.decision_reason or "", note=a.decision_note)
    return AthleteOut(
        id=a.id, is_self=a.is_self, name=a.name, birth_date=a.birth_date, age=age, age_category=age_category(age),
        sex=a.sex, experience=a.experience, previous_club=a.previous_club, gear=a.gear,
        health_condition=a.health_condition, allergy=a.allergy, injury=a.injury,
        emergency_same_as_account=a.emergency_same_as_account, emergency_name=a.emergency_name,
        emergency_phone=a.emergency_phone, program_id=a.program_id,
        program_name=a.program.name if a.program else "", status=a.status, reg_no=a.reg_no,
        submitted_at=a.submitted_at, media_consent=a.media_consent, trial=trial, decision=decision,
        report=parent_report_out(a, venues),
        former_member=a.former_member, former_level_id=a.former_level_id,
        former_level=LevelRef(id=a.former_level.id, name=a.former_level.name) if a.former_level else None,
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
        "former_member", "former_level_id",
    ):
        setattr(a, field, getattr(body, field))


async def add_athlete(db: AsyncSession, user_id: uuid.UUID, body: AthleteIn) -> Athlete:
    profile = await get_profile(db, user_id)
    root = await family_root_id(db, user_id)
    if profile.kind == "self":
        if (await list_athletes(db, root)):
            raise AppException("REGISTRATION_SELF_ONLY", "Akun ini mendaftarkan diri sendiri saja.", 409)
        if body.emergency_same_as_account:
            # An adult's emergency contact cannot be the adult themself.
            raise AppException("REGISTRATION_EMERGENCY_REQUIRED", "Isi nama dan nomor kontak darurat.", 422)
    _check_age(body.birth_date, profile.kind)
    await _active_program(db, body.program_id)
    await _check_former_level(db, body)
    athlete = Athlete(id=uuid.uuid4(), account_id=root, is_self=profile.kind == "self")
    _apply(athlete, body)
    db.add(athlete)
    await db.commit()
    return await _reload(db, athlete.id)


async def _own_draft(db: AsyncSession, account_id: uuid.UUID, athlete_id: uuid.UUID) -> Athlete:
    athlete = await db.get(Athlete, athlete_id)
    # Someone else's athlete is reported as missing, not as forbidden.
    if athlete is None or athlete.account_id != account_id:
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
    root = await family_root_id(db, user_id)
    athlete = await _own_draft(db, root, athlete_id)
    if profile.kind == "self" and body.emergency_same_as_account:
        raise AppException("REGISTRATION_EMERGENCY_REQUIRED", "Isi nama dan nomor kontak darurat.", 422)
    _check_age(body.birth_date, profile.kind)
    await _active_program(db, body.program_id)
    await _check_former_level(db, body)
    _apply(athlete, body)
    await db.commit()
    return await _reload(db, athlete.id)


async def delete_athlete(db: AsyncSession, user_id: uuid.UUID, athlete_id: uuid.UUID) -> None:
    root = await family_root_id(db, user_id)
    athlete = await _own_draft(db, root, athlete_id)
    await db.delete(athlete)
    await db.commit()
    # Drafts never reach the family endpoints that create athlete_files (they
    # require a non-draft athlete), so this is a no-op in practice today —
    # kept so a future hard-delete path doesn't silently leave files behind.
    from app.core import storage

    storage.remove_athlete_dir(athlete_id)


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


async def _sync_emergency_contact(db: AsyncSession, athlete: Athlete) -> None:
    """Carry the registration's own emergency contact into athlete_contacts.

    Only for an athlete whose emergency contact is someone other than the
    account holder (contract Profil anak T1): the account holder is implied
    contact 1 via `account_holder.is_emergency_contact`, so nothing is
    created when `emergency_same_as_account` is true. Idempotent — skipped
    if an order-1 contact already exists (a resubmission, or one the parent
    already edited under Profil anak since).
    """
    if athlete.emergency_same_as_account or not athlete.emergency_name or not athlete.emergency_phone:
        return
    existing = (
        await db.execute(
            select(AthleteContact.id).where(
                AthleteContact.athlete_id == athlete.id, AthleteContact.emergency_order == 1,
            )
        )
    ).first()
    if existing is not None:
        return
    db.add(AthleteContact(
        id=uuid.uuid4(), athlete_id=athlete.id, name=athlete.emergency_name, relation="Kontak darurat",
        phone=athlete.emergency_phone, can_pickup=False, emergency_order=1,
    ))


async def submit(db: AsyncSession, user: User, body: SubmitIn) -> list[Athlete]:
    """Send every draft of the account: REG numbers, status pending, consents recorded."""
    await get_profile(db, user.id)
    root = await family_root_id(db, user.id)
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
        drafts = [a for a in await list_athletes(db, root) if a.status == "draft"]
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
            await _sync_emergency_contact(db, a)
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


# ── Admin registration review — Tahap A (pendaftaran-a-api.md) ─────────────

#: Order the admin list by stage, "baru" first. Keputusan sits between asesmen and selesai.
_STAGE_RANK = {"baru": 0, "jadwal": 1, "asesmen": 2, "keputusan": 3, "selesai": 4}


def stage_of(a: Athlete) -> str:
    """Derived, never stored (contract §Tahap, extended for Tahap B)."""
    if a.status in ("declined", "active", "cuti", "nonaktif"):
        return "selesai"
    if a.status != "trial":
        return "baru"  # pending, including right after a "tidak hadir"
    if not a.trial_attended:
        return "jadwal"
    if a.decision is not None:
        return "selesai"  # decision saved, report not yet published
    if a.assessment is not None:
        return "keputusan"
    return "asesmen"


def is_report_published(a: Athlete) -> bool:
    """Tahap B §Stage: Tahap-A reject counts as published — unchanged behaviour."""
    return a.report_published_at is not None or a.status in ("declined", "active", "cuti", "nonaktif")


def _wib_date(value: datetime) -> date:
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(CLUB_TZ).date()


def waiting_days(submitted_at: datetime | None, stage: str, today: date) -> int:
    """Calendar days in WIB since submission; a finished review waits for nothing."""
    if stage == "selesai" or submitted_at is None:
        return 0
    return (today - _wib_date(submitted_at)).days


def trial_window(today: date) -> list[date]:
    """28 days, starting tomorrow (WIB) — the window a trial session can fall in."""
    start = today + timedelta(days=1)
    return [start + timedelta(days=i) for i in range(28)]


async def venues_map(db: AsyncSession) -> dict[uuid.UUID, str]:
    return {v.id: v.name for v in (await db.execute(select(Venue))).scalars().all()}


async def _admin_athlete(db: AsyncSession, athlete_id: uuid.UUID) -> Athlete:
    """An athlete as the admin review sees it — a draft was never sent, so it is 'missing' here."""
    athlete = await db.get(Athlete, athlete_id)
    if athlete is None or athlete.status == "draft":
        raise _not_found()
    return athlete


async def _lock_admin_athlete(db: AsyncSession, athlete_id: uuid.UUID) -> Athlete:
    """Like _admin_athlete, but holds the row lock until commit.

    Without this, two near-simultaneous requests on the same athlete (a
    double click on "tidak hadir", two tabs rejecting the same child) both
    read the same starting stage and both apply their change — an absence
    counted twice, or a reject racing a schedule. Postgres enforces the
    serialization; SQLite (tests) silently ignores FOR UPDATE, which is fine
    there since the suite never relies on it for sqlite.
    """
    athlete = (
        await db.execute(select(Athlete).where(Athlete.id == athlete_id).with_for_update())
    ).scalar_one_or_none()
    if athlete is None or athlete.status == "draft":
        raise _not_found()
    return athlete


async def _booked_counts(db: AsyncSession, session_ids: list[uuid.UUID], exclude: uuid.UUID | None = None) -> dict:
    """session_id -> number of children holding that trial, attendance null or true."""
    if not session_ids:
        return {}
    stmt = select(Athlete.trial_session_id, func.count()).where(
        Athlete.trial_session_id.in_(session_ids),
        Athlete.status == "trial",
        or_(Athlete.trial_attended.is_(None), Athlete.trial_attended.is_(True)),
    )
    if exclude is not None:
        stmt = stmt.where(Athlete.id != exclude)
    rows = (await db.execute(stmt.group_by(Athlete.trial_session_id))).all()
    return dict(rows)


async def list_admin_registrations(
    db: AsyncSession, stage: str, q: str | None, page: int, per_page: int
) -> AdminRegistrationList:
    rows = list((await db.execute(select(Athlete).where(Athlete.status != "draft"))).scalars().all())
    today = club_today()
    account_ids = {a.account_id for a in rows}
    accounts = (
        {u.id: u for u in (await db.execute(select(User).where(User.id.in_(account_ids)))).scalars().all()}
        if account_ids else {}
    )
    venues = await venues_map(db)

    enriched = [(a, stage_of(a)) for a in rows]
    enriched = [(a, s, waiting_days(a.submitted_at, s, today)) for a, s in enriched]

    counts = Counts(
        semua=len(enriched),
        baru=sum(1 for _, s, _ in enriched if s == "baru"),
        jadwal=sum(1 for _, s, _ in enriched if s == "jadwal"),
        asesmen=sum(1 for _, s, _ in enriched if s == "asesmen"),
        keputusan=sum(1 for _, s, _ in enriched if s == "keputusan"),
        selesai=sum(1 for _, s, _ in enriched if s == "selesai"),
        baru_menunggu_2_hari=sum(1 for _, s, wd in enriched if s == "baru" and wd >= 2),
    )

    if stage and stage != "semua":
        enriched = [e for e in enriched if e[1] == stage]
    if q:
        needle = q.strip().lower()
        enriched = [
            e for e in enriched
            if needle in e[0].name.lower() or needle in (e[0].reg_no or "").lower()
        ]

    enriched.sort(key=lambda e: (_STAGE_RANK[e[1]], e[0].submitted_at or datetime.min))
    total = len(enriched)
    start = (page - 1) * per_page
    page_rows = enriched[start:start + per_page]

    items = []
    for a, s, wd in page_rows:
        age = age_on(a.birth_date, today)
        trial = None
        if a.trial_session_id and a.trial_session is not None:
            sess = a.trial_session
            start, end, venue = session_schedule(sess, venues)
            trial = ListTrialOut(date=sess.date, start=start, end=end, venue=venue, contacted=a.trial_contacted)
        parent = accounts.get(a.account_id)
        items.append(AdminRegistrationItem(
            id=a.id, reg_no=a.reg_no or "", name=a.name, age=age, age_category=age_category(age),
            program=ProgramRef(id=a.program_id, name=a.program.name if a.program else ""),
            parent_name=parent.name if parent else "",
            stage=s, status=a.status, submitted_at=a.submitted_at, waiting_days=wd, trial=trial,
            decision_reason=a.decision_reason if s == "selesai" else None,
            former_member=a.former_member,
            report_published_at=(
                a.report_published_at or a.decided_at
                if s == "selesai" and is_report_published(a) else None
            ),
        ))
    return AdminRegistrationList(items=items, counts=counts, total=total, page=page, per_page=per_page)


async def _family_admin_out(db: AsyncSession, owner_id: uuid.UUID) -> FamilyAdminOut:
    """Keluarga & akses, Tahap 2: the family block on the admin detail panel."""
    owner_user = await db.get(User, owner_id)
    owner_profile = await db.get(RegistrantProfile, owner_id)
    linked = (
        await db.execute(select(RegistrantProfile).where(RegistrantProfile.family_owner_id == owner_id))
    ).scalars().all()

    members = [
        FamilyMemberAdminOut(
            user_id=owner_id, name=owner_user.name if owner_user else "",
            relation=owner_profile.relation if owner_profile else None,
            email=owner_user.email if owner_user else "", is_owner=True,
        )
    ]
    for profile in linked:
        linked_user = await db.get(User, profile.user_id)
        if linked_user is None:
            continue
        members.append(FamilyMemberAdminOut(
            user_id=profile.user_id, name=linked_user.name, relation=profile.relation,
            email=linked_user.email, is_owner=False,
        ))

    inv = (
        await db.execute(
            select(FamilyInvitation).where(FamilyInvitation.owner_id == owner_id, FamilyInvitation.status == "pending")
        )
    ).scalar_one_or_none()
    invitation = None
    if inv is not None and inv.expires_at >= _now():
        invitation = FamilyInvitationAdminOut(email=inv.email, relation=inv.relation, expires_at=inv.expires_at)
    return FamilyAdminOut(members=members, invitation=invitation)


async def _lock_family_profile(db: AsyncSession, user_id: uuid.UUID) -> RegistrantProfile | None:
    """The row-level lock a concurrency test exercises: a named step (like

    family/service.py's `_find_race` / `_get_document` / `_gallery_count`)
    so a test can widen the race window around it specifically.
    """
    return (
        await db.execute(select(RegistrantProfile).where(RegistrantProfile.user_id == user_id).with_for_update())
    ).scalar_one_or_none()


async def revoke_family_member(db: AsyncSession, owner_id: uuid.UUID, user_id: uuid.UUID) -> str | None:
    """Admin cabut akses akun ayah/ibu kedua (contract §API, admin-only).

    The profile row is locked FOR UPDATE: two quick clicks on the same
    member serialize here, so only the first commits the revoke (one
    "akses dicabut" notification) and the second — re-reading the row
    after the first's commit — finds family_owner_id already cleared and
    gets the same FAMILY_MEMBER_NOT_FOUND an already-revoked click would.
    """
    if user_id == owner_id:
        raise AppException("CANNOT_REVOKE_OWNER", "Akun pemilik tidak bisa dicabut aksesnya.", 409)
    profile = await _lock_family_profile(db, user_id)
    if profile is None or profile.family_owner_id != owner_id:
        raise AppException("FAMILY_MEMBER_NOT_FOUND", "Akun keluarga tidak ditemukan.", 404)
    relation = profile.relation
    profile.family_owner_id = None
    db.add(Notification(
        id=uuid.uuid4(), user_id=user_id, title="Akses keluarga dicabut",
        message="Akses Anda ke data anak di Allstar dicabut oleh admin.", type="info", link=None,
    ))
    await db.commit()
    return relation


async def get_admin_detail(db: AsyncSession, athlete_id: uuid.UUID) -> AdminRegistrationDetail:
    athlete = await _admin_athlete(db, athlete_id)
    account = await db.get(User, athlete.account_id)
    profile = await db.get(RegistrantProfile, athlete.account_id)
    today = club_today()
    stage = stage_of(athlete)
    age = age_on(athlete.birth_date, today)
    checks = {k: bool((athlete.review_checks or {}).get(k, False)) for k in REVIEW_CHECK_KEYS}

    trial = None
    if athlete.trial_session_id and athlete.trial_session is not None:
        sess = athlete.trial_session
        venues = await venues_map(db)
        start, end, venue = session_schedule(sess, venues)
        coach = None
        if athlete.trial_coach is not None:
            c = athlete.trial_coach
            coach = CoachRef(id=c.id, name=c.user.name if c.user else "", specialization=c.specialization)
        trial = TrialDetailOut(
            session_id=sess.id, date=sess.date, start=start, end=end, venue=venue, coach=coach,
            contacted=athlete.trial_contacted, attended=athlete.trial_attended,
            absences=athlete.trial_absences, scheduled_at=athlete.trial_scheduled_at,
        )

    decision = None
    if athlete.status == "declined":
        decision = DecisionOut(
            reason=athlete.decision_reason or "", note=athlete.decision_note,
            decided_at=athlete.decided_at,
            decided_by_name=athlete.decided_by_user.name if athlete.decided_by_user else None,
        )

    venues_for_placement = await venues_map(db)
    return AdminRegistrationDetail(
        id=athlete.id, reg_no=athlete.reg_no or "", name=athlete.name, birth_date=athlete.birth_date,
        age=age, age_category=age_category(age), sex=athlete.sex,
        program={
            "id": athlete.program_id,
            "name": athlete.program.name if athlete.program else "",
            "kind": athlete.program.kind if athlete.program else "",
        },
        experience=athlete.experience, previous_club=athlete.previous_club, gear=athlete.gear,
        health_condition=athlete.health_condition, allergy=athlete.allergy, injury=athlete.injury,
        emergency_same_as_account=athlete.emergency_same_as_account, emergency_name=athlete.emergency_name,
        emergency_phone=athlete.emergency_phone, media_consent=athlete.media_consent,
        submitted_at=athlete.submitted_at, waiting_days=waiting_days(athlete.submitted_at, stage, today),
        stage=stage, status=athlete.status,
        parent=ParentRef(
            name=account.name if account else "", relation=profile.relation if profile else None,
            phone=profile.phone if profile else "", email=account.email if account else "",
            kind=profile.kind if profile else "",
        ),
        checks=ChecksOut(**checks), trial=trial, decision=decision,
        family=await _family_admin_out(db, athlete.account_id),
        former_member=athlete.former_member,
        former_level=LevelRef(id=athlete.former_level.id, name=athlete.former_level.name) if athlete.former_level else None,
        assessment=await _assessment_out(db, athlete),
        placement=await _placement_out(db, athlete, stage, venues_for_placement),
    )


async def update_checks(db: AsyncSession, athlete_id: uuid.UUID, body: ChecksIn) -> Athlete:
    athlete = await _lock_admin_athlete(db, athlete_id)
    if stage_of(athlete) != "baru":
        raise AppException(
            "REGISTRATION_REVIEW_WRONG_STAGE", "Cek data hanya bisa diubah pada tahap baru.", 409
        )
    athlete.review_checks = {k: getattr(body, k) for k in REVIEW_CHECK_KEYS}
    await db.commit()
    return await _reload(db, athlete.id)


async def list_coaches(db: AsyncSession) -> list[CoachOut]:
    rows = (await db.execute(select(CoachProfile).where(CoachProfile.status == "active"))).scalars().all()
    return [
        CoachOut(id=c.id, name=c.user.name if c.user else "", specialization=c.specialization, position=c.position)
        for c in rows
    ]


async def _trial_slot_groups(db: AsyncSession, slots: list[ProgramSlot]) -> list[tuple[ProgramSlot, str | None]]:
    """One sesi coba per day, time and place, as the design lists them.

    Reguler Weekend meets as one slot per class (Swift 10–12, Canopus 1..3 and
    Sirius 10–14); a newcomer has no class yet, so those collapse into one
    choice. The representative is the all-classes slot, else the lowest class
    (its hours are the sesi coba's, so the list, the parent's account and the
    email agree). Returns (representative, level name or None when merged).
    """
    order = {lv.id: (lv.order_index, lv.name) for lv in (await db.execute(select(ClassLevel))).scalars().all()}
    groups: dict[tuple[int, time, uuid.UUID | None], list[ProgramSlot]] = {}
    for s in slots:
        groups.setdefault((s.weekday, s.start_time, s.venue_id), []).append(s)
    out = []
    for members in groups.values():
        rep = min(members, key=lambda s: (s.class_level_id is not None, order.get(s.class_level_id, (0, ""))[0]))
        level = order[rep.class_level_id][1] if len(members) == 1 and rep.class_level_id in order else None
        out.append((rep, level))
    return out


async def _representative_slot(
    db: AsyncSession, program_id: uuid.UUID, program_slot_id: uuid.UUID
) -> tuple[ProgramSlot, str | None]:
    """The (representative slot, merged level name) GET /trial-slots offers for this program.

    A slot that belongs to another program, or one a class merged away (e.g.
    the Canopus-only sub-slot of a day the newcomer choice already covers),
    is not a real choice — both are refused the same way, by the same code,
    since from the caller's side both mean "that is not one of the options
    you were shown".
    """
    slots = (
        await db.execute(
            select(ProgramSlot).where(ProgramSlot.program_id == program_id, ProgramSlot.is_active.is_(True))
        )
    ).scalars().all()
    for rep, level_name in await _trial_slot_groups(db, list(slots)):
        if rep.id == program_slot_id:
            return rep, level_name
    raise AppException(
        "REGISTRATION_SLOT_INVALID",
        "Slot jadwal bukan pilihan sesi coba yang tersedia untuk program ini.",
        422,
    )


def _build_trial_slot_item(
    slot: ProgramSlot, level_name: str | None, d: date, capacity: int, booked: int, venues: dict[uuid.UUID, str],
    trial_session_id: uuid.UUID | None = None,
) -> TrialSlotItem:
    return TrialSlotItem(
        key=f"{slot.id}:{d.isoformat()}", program_slot_id=slot.id, date=d, weekday=slot.weekday,
        start=slot.start_time, end=slot.end_time, venue=venues.get(slot.venue_id), level_name=level_name,
        capacity=capacity, booked=booked, full=booked >= capacity,
        custom=False, trial_session_id=trial_session_id,
    )


def _build_custom_trial_slot_item(sess: TrialSession, venues: dict[uuid.UUID, str], booked: int) -> TrialSlotItem:
    """A slot khusus as a TrialSlotItem (pendaftaran-slot-khusus.md §API)."""
    return TrialSlotItem(
        key=f"custom:{sess.id}", program_slot_id=None, date=sess.date, weekday=sess.date.weekday(),
        start=sess.start_time, end=sess.end_time, venue=venues.get(sess.venue_id), level_name=None,
        capacity=sess.capacity, booked=booked, full=booked >= sess.capacity,
        custom=True, trial_session_id=sess.id,
    )


async def list_venues(db: AsyncSession) -> list[VenueOut]:
    rows = (
        await db.execute(select(Venue).where(Venue.is_active.is_(True)).order_by(Venue.name))
    ).scalars().all()
    return [VenueOut(id=v.id, name=v.name) for v in rows]


async def _custom_trial_slots(db: AsyncSession) -> list[TrialSlotItem]:
    """Every slot khusus with date >= today (today: end > now — walk-in), any program.

    (pendaftaran-slot-khusus.md §API GET /trial-slots) Shown to every child's
    schedule picker regardless of program — a slot khusus is not tied to one.
    """
    today = club_today()
    rows = (
        await db.execute(
            select(TrialSession).where(TrialSession.program_slot_id.is_(None), TrialSession.date >= today)
        )
    ).scalars().all()
    now_time = club_now().time()
    # Walk-in: a slot khusus today stays bookable until it ENDS (not starts).
    rows = [s for s in rows if s.date > today or s.end_time > now_time]
    booked = await _booked_counts(db, [s.id for s in rows])
    venues = await venues_map(db)
    return [_build_custom_trial_slot_item(s, venues, booked.get(s.id, 0)) for s in rows]


async def list_trial_slots(db: AsyncSession, athlete_id: uuid.UUID) -> list[TrialSlotItem]:
    athlete = await _admin_athlete(db, athlete_id)
    # Queried, not athlete.program.slots: an expired relationship would lazy-load
    # outside the async context (MissingGreenlet).
    slots = (
        await db.execute(
            select(ProgramSlot).where(ProgramSlot.program_id == athlete.program_id, ProgramSlot.is_active.is_(True))
        )
    ).scalars().all()
    groups = await _trial_slot_groups(db, list(slots))
    today = club_today()
    window = trial_window(today)

    slot_ids = [rep.id for rep, _ in groups]
    sessions = (
        (await db.execute(
            select(TrialSession).where(TrialSession.program_slot_id.in_(slot_ids), TrialSession.date.in_(window))
        )).scalars().all()
        if slot_ids else []
    )
    sess_by_key = {(s.program_slot_id, s.date): s for s in sessions}
    booked = await _booked_counts(db, [s.id for s in sessions])
    venues = await venues_map(db)

    items = []
    for slot, level_name in groups:
        for d in window:
            if d.weekday() != slot.weekday:
                continue
            sess = sess_by_key.get((slot.id, d))
            capacity = sess.capacity if sess else 6
            n_booked = booked.get(sess.id, 0) if sess else 0
            items.append(_build_trial_slot_item(slot, level_name, d, capacity, n_booked, venues, sess.id if sess else None))
    items.extend(await _custom_trial_slots(db))
    items.sort(key=lambda i: (i.date, i.start))
    return items


async def _lock_trial_session(
    db: AsyncSession, program_slot_id: uuid.UUID, d: date, default_capacity: int = 6
) -> TrialSession:
    """The trial_sessions row for (slot, date), locked until commit; created if missing.

    Locking happens before anyone counts `booked`, so two concurrent writers
    (two schedule calls, or a schedule racing a capacity change) for the same
    day serialize on this row instead of both reading a stale count and both
    deciding the seat is free. The creation itself can race too: two inserts
    for the same (program_slot_id, date) hit the unique constraint, so the
    loser rolls back to a savepoint (not the whole transaction — any lock the
    caller already took, e.g. on the athlete, must survive) and locks the
    winner's row instead.
    """
    sess = (
        await db.execute(
            select(TrialSession)
            .where(TrialSession.program_slot_id == program_slot_id, TrialSession.date == d)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if sess is not None:
        return sess
    try:
        async with db.begin_nested():
            sess = TrialSession(id=uuid.uuid4(), program_slot_id=program_slot_id, date=d, capacity=default_capacity)
            db.add(sess)
            await db.flush()
    except IntegrityError:
        sess = (
            await db.execute(
                select(TrialSession)
                .where(TrialSession.program_slot_id == program_slot_id, TrialSession.date == d)
                .with_for_update()
            )
        ).scalar_one()
    return sess


async def _find_duplicate_custom_slot(
    db: AsyncSession, d: date, start: time, end: time, venue_id: uuid.UUID
) -> TrialSession | None:
    """The pre-check for TRIAL_SESSION_EXISTS — a named step so tests can widen
    the race window around it, same as `_booked_counts` for the schedule race.
    """
    return (
        await db.execute(
            select(TrialSession).where(
                TrialSession.program_slot_id.is_(None),
                TrialSession.date == d,
                TrialSession.start_time == start,
                TrialSession.end_time == end,
                TrialSession.venue_id == venue_id,
            )
        )
    ).scalar_one_or_none()


async def create_trial_session(
    db: AsyncSession, body: TrialSessionCreate, created_by: uuid.UUID | None
) -> TrialSlotItem:
    """POST /trial-sessions — admin-made slot khusus, for every program at once."""
    today = club_today()
    if body.date < today or body.date > today + timedelta(days=90):
        raise AppException(
            "TRIAL_DATE_OUT_OF_RANGE", "Tanggal sesi coba harus di antara hari ini dan 90 hari ke depan.", 422
        )
    if body.end <= body.start:
        raise AppException("TRIAL_TIME_INVALID", "Jam selesai harus lebih besar dari jam mulai.", 422)
    # Walk-in trial: a slot khusus for "right now" is allowed — today only the
    # END has to be still ahead (a slot that already finished is refused).
    if body.date == today and body.end <= club_now().time():
        raise AppException("TRIAL_TIME_PASSED", "Jam selesai sudah lewat untuk hari ini.", 422)

    venue = await db.get(Venue, body.venue_id)
    if venue is None or not venue.is_active:
        raise AppException("REGISTRATION_VENUE_INVALID", "Tempat tidak ditemukan atau tidak aktif.", 422)

    dup = await _find_duplicate_custom_slot(db, body.date, body.start, body.end, body.venue_id)
    if dup is not None:
        raise AppException(
            "TRIAL_SESSION_EXISTS", "Slot khusus dengan tanggal, jam dan tempat yang sama sudah ada.", 409
        )

    sess = TrialSession(
        id=uuid.uuid4(), program_slot_id=None, date=body.date, start_time=body.start, end_time=body.end,
        venue_id=body.venue_id, capacity=body.capacity, created_by=created_by,
    )
    try:
        async with db.begin_nested():
            db.add(sess)
            await db.flush()
    except IntegrityError:
        # The pre-check above has a race window (two admins creating the same
        # slot khusus at once); uq_trial_sessions_custom_slot is the real
        # guarantee. The loser rolls back only its SAVEPOINT, not the whole
        # transaction, since a caller-held lock (e.g. on an athlete) must survive.
        raise AppException(
            "TRIAL_SESSION_EXISTS", "Slot khusus dengan tanggal, jam dan tempat yang sama sudah ada.", 409
        ) from None
    await db.commit()
    await db.refresh(sess)
    venues = await venues_map(db)
    return _build_custom_trial_slot_item(sess, venues, 0)


async def delete_trial_session(db: AsyncSession, session_id: uuid.UUID) -> None:
    """DELETE /trial-sessions/{id} — slot khusus only, and only while empty."""
    sess = (
        await db.execute(select(TrialSession).where(TrialSession.id == session_id).with_for_update())
    ).scalar_one_or_none()
    if sess is None:
        raise _not_found()
    if sess.program_slot_id is not None:
        raise AppException("TRIAL_SESSION_NOT_CUSTOM", "Hanya slot khusus yang bisa dihapus di sini.", 422)
    n_booked = (await _booked_counts(db, [sess.id])).get(sess.id, 0)
    if n_booked > 0:
        raise AppException(
            "TRIAL_SESSION_IN_USE", "Slot khusus ini sudah dipakai atlet dan tidak bisa dihapus.", 409
        )
    await db.delete(sess)
    await db.commit()


async def _slot_item_for_session(db: AsyncSession, sess: TrialSession, venues: dict[uuid.UUID, str]) -> TrialSlotItem:
    """TrialSlotItem for an already-located session, slot program or khusus."""
    booked = (await _booked_counts(db, [sess.id])).get(sess.id, 0)
    if sess.program_slot_id is not None:
        # db.get, not sess.program_slot: an attribute not already eager-loaded
        # on this object would lazy-load outside the async context.
        slot = await db.get(ProgramSlot, sess.program_slot_id)
        rep, level_name = await _representative_slot(db, slot.program_id, slot.id)
        return _build_trial_slot_item(rep, level_name, sess.date, sess.capacity, booked, venues, sess.id)
    return _build_custom_trial_slot_item(sess, venues, booked)


async def set_trial_capacity(db: AsyncSession, body: CapacityIn) -> TrialSlotItem:
    if body.trial_session_id is not None:
        sess = (
            await db.execute(select(TrialSession).where(TrialSession.id == body.trial_session_id).with_for_update())
        ).scalar_one_or_none()
        if sess is None:
            raise AppException("TRIAL_SESSION_NOT_FOUND", "Sesi coba tidak ditemukan.", 422)
    else:
        slot = await db.get(ProgramSlot, body.program_slot_id)
        if slot is None:
            raise AppException("REGISTRATION_SLOT_NOT_FOUND", "Slot jadwal tidak ditemukan.", 422)
        await _representative_slot(db, slot.program_id, slot.id)
        sess = await _lock_trial_session(db, slot.id, body.date)

    n_booked = (await _booked_counts(db, [sess.id])).get(sess.id, 0)
    if body.capacity < n_booked:
        raise AppException(
            "TRIAL_CAPACITY_BELOW_BOOKED",
            f"Kapasitas tidak boleh kurang dari {n_booked} anak yang sudah terdaftar di sesi ini.",
            409,
        )
    sess.capacity = body.capacity
    await db.commit()
    await db.refresh(sess)

    venues = await venues_map(db)
    return await _slot_item_for_session(db, sess, venues)


async def schedule_trial(db: AsyncSession, athlete_id: uuid.UUID, body: ScheduleIn) -> Athlete:
    athlete = await _lock_admin_athlete(db, athlete_id)
    stage = stage_of(athlete)
    if stage not in ("baru", "jadwal"):
        raise AppException(
            "REGISTRATION_REVIEW_WRONG_STAGE",
            "Jadwal sesi coba hanya bisa diatur pada tahap baru atau jadwal.",
            409,
        )
    checks = athlete.review_checks or {}
    if not all(checks.get(k) for k in REVIEW_CHECK_KEYS):
        raise AppException("REVIEW_CHECKS_INCOMPLETE", "Lengkapi keempat pemeriksaan data dulu.", 422)

    today = club_today()
    rep = None
    sess: TrialSession | None = None
    if body.trial_session_id is not None:
        # Locked read only: an unlocked existence check here, followed later by
        # a second (locked) fetch, leaves a window where another admin's delete
        # of this still-empty slot khusus turns into an unhandled NoResultFound
        # (500) instead of a clean 422. One locked select closes that window.
        sess = (
            await db.execute(select(TrialSession).where(TrialSession.id == body.trial_session_id).with_for_update())
        ).scalar_one_or_none()
        if sess is None or sess.program_slot_id is not None:
            raise AppException(
                "REGISTRATION_SLOT_INVALID", "Slot khusus yang dipilih tidak ditemukan.", 422
            )
        # Walk-in: today's slot khusus can still be booked while it is running.
        if sess.date < today or (sess.date == today and sess.end_time <= club_now().time()):
            raise AppException(
                "REGISTRATION_TRIAL_DATE_INVALID", "Tanggal atau jam slot khusus ini sudah lewat.", 422
            )
    else:
        rep, _level = await _representative_slot(db, athlete.program_id, body.program_slot_id)
        if body.date not in trial_window(today) or body.date.weekday() != rep.weekday:
            raise AppException(
                "REGISTRATION_TRIAL_DATE_INVALID",
                "Tanggal di luar jendela 28 hari ke depan atau tidak cocok hari slot.",
                422,
            )

    coach = await db.get(CoachProfile, body.coach_id)
    if coach is None:
        raise AppException("REGISTRATION_COACH_NOT_FOUND", "Coach tidak ditemukan.", 422)
    if coach.status != "active":
        raise AppException("REGISTRATION_COACH_INACTIVE", "Coach tidak aktif.", 422)

    if sess is None:
        sess = await _lock_trial_session(db, rep.id, body.date)
    n_booked = (await _booked_counts(db, [sess.id], exclude=athlete.id)).get(sess.id, 0)
    if n_booked >= sess.capacity:
        raise AppException("TRIAL_SLOT_FULL", "Sesi coba sudah penuh.", 409)

    athlete.trial_session_id = sess.id
    athlete.trial_coach_id = coach.id
    athlete.trial_contacted = body.contacted
    athlete.status = "trial"
    athlete.trial_attended = None
    athlete.trial_scheduled_at = _now()
    await db.commit()
    return await _reload(db, athlete.id)


async def mark_contacted(db: AsyncSession, athlete_id: uuid.UUID, body: TrialContactIn) -> Athlete:
    athlete = await _admin_athlete(db, athlete_id)
    athlete.trial_contacted = body.contacted
    await db.commit()
    return await _reload(db, athlete.id)


async def record_attendance(db: AsyncSession, athlete_id: uuid.UUID, body: AttendanceIn) -> Athlete:
    athlete = await _lock_admin_athlete(db, athlete_id)
    if stage_of(athlete) != "jadwal":
        raise AppException(
            "REGISTRATION_REVIEW_WRONG_STAGE", "Kehadiran hanya bisa dicatat pada tahap jadwal.", 409
        )
    sess = athlete.trial_session
    today = club_today()
    if sess is None or sess.date > today:
        raise AppException("TRIAL_NOT_YET", "Tanggal sesi coba belum tiba.", 422)

    if body.attended:
        athlete.trial_attended = True
    else:
        athlete.trial_attended = None
        athlete.trial_absences += 1
        athlete.trial_session_id = None
        athlete.trial_coach_id = None
        athlete.trial_scheduled_at = None
        athlete.status = "pending"
    await db.commit()
    return await _reload(db, athlete.id)


async def reject_registration(
    db: AsyncSession, athlete_id: uuid.UUID, body: RejectIn, decided_by: uuid.UUID | None
) -> Athlete:
    athlete = await _lock_admin_athlete(db, athlete_id)
    if stage_of(athlete) not in ("baru", "jadwal", "asesmen"):
        raise AppException(
            "REGISTRATION_REVIEW_WRONG_STAGE", "Penolakan hanya bisa dilakukan sebelum pendaftaran selesai.", 409
        )
    athlete.status = "declined"
    athlete.decision_reason = body.reason
    athlete.decision_note = body.note
    athlete.decided_at = _now()
    athlete.decided_by = decided_by
    athlete.trial_session_id = None
    athlete.trial_coach_id = None
    await db.commit()
    return await _reload(db, athlete.id)


# ── Tahap B — asesmen, penempatan & keputusan, laporan ─────────────────────

#: Top curriculum categories a material must sit under to be assessable (contract §Owner decision 2).
TOP_CODES = ("teknik", "trik")


async def _active_tiers(db: AsyncSession) -> list[TrainingTier]:
    rows = (
        await db.execute(select(TrainingTier).where(TrainingTier.is_active.is_(True)).order_by(TrainingTier.order_index))
    ).scalars().all()
    return list(rows)


async def _active_levels(db: AsyncSession) -> list[ClassLevel]:
    rows = (
        await db.execute(select(ClassLevel).where(ClassLevel.is_active.is_(True)).order_by(ClassLevel.order_index))
    ).scalars().all()
    return list(rows)


async def list_levels(db: AsyncSession) -> list[LevelOut]:
    return [LevelOut(id=lv.id, name=lv.name, order=lv.order_index) for lv in await _active_levels(db)]


async def _eligible_materials_map(
    db: AsyncSession, *, active_tiers_only: bool = True
) -> dict[uuid.UUID, tuple[CurriculumMaterial, TrainingTier, CurriculumCategory, str]]:
    """material_id -> (material, tier, subcategory, top_code), active Teknik/Trik materials.

    `active_tiers_only=True` (the picker, GET /assessment-materials, and new
    scores on PUT /assessment) excludes materials whose tier was deactivated
    after the fact. `active_tiers_only=False` is for re-saving an athlete's
    already-scored materials: the material itself must still be active and
    Teknik/Trik, but a tier deactivated later must not block re-saving scores
    that already existed under it (contract: re-save after a tier is retired).
    """
    categories = (await db.execute(select(CurriculumCategory))).scalars().all()
    cat_by_id = {c.id: c for c in categories}

    def top_code_of(subcategory_id: uuid.UUID) -> str | None:
        sub = cat_by_id.get(subcategory_id)
        if sub is None or sub.parent_id is None:
            return None
        parent = cat_by_id.get(sub.parent_id)
        return parent.code if parent else None

    if active_tiers_only:
        tiers = {t.id: t for t in await _active_tiers(db)}
    else:
        tiers = {t.id: t for t in (await db.execute(select(TrainingTier))).scalars().all()}
    materials = (
        await db.execute(select(CurriculumMaterial).where(CurriculumMaterial.is_active.is_(True)))
    ).scalars().all()

    out: dict[uuid.UUID, tuple] = {}
    for m in materials:
        top = top_code_of(m.subcategory_id)
        if top not in TOP_CODES:
            continue
        tier = tiers.get(m.tier_id)
        if tier is None:
            continue
        sub = cat_by_id.get(m.subcategory_id)
        if sub is None:
            continue
        out[m.id] = (m, tier, sub, top)
    return out


async def list_assessment_materials(db: AsyncSession) -> list[AssessmentMaterialOut]:
    eligible = await _eligible_materials_map(db)
    rows = sorted(
        eligible.values(),
        key=lambda row: (row[1].order_index, 0 if row[3] == "teknik" else 1, row[2].order_index, row[0].order_index),
    )
    out = []
    for m, tier, sub, top in rows:
        hint = (m.objective or "").strip()[:140] or None
        disciplines = [DisciplineRef(id=d.id, name=d.name) for d in m.disciplines if d.is_active]
        out.append(AssessmentMaterialOut(
            id=m.id, name=m.name, hint=hint, tier=TierRef(id=tier.id, name=tier.name, order=tier.order_index),
            subcategory=sub.name, top=top, disciplines=disciplines,
        ))
    return out


def _tier_avg(scores: list["RegistrationAssessmentScore"], order: int) -> float:
    vals = [s.score for s in scores if s.tier_order == order]
    return sum(vals) / len(vals) if vals else 0.0


def suggested_level_id(
    scores: list["RegistrationAssessmentScore"], tiers: list[TrainingTier], levels: list[ClassLevel]
) -> uuid.UUID | None:
    """Tahap B §Suggested level — only defined for exactly 3 tiers and 5 levels."""
    if len(tiers) != 3 or len(levels) != 5 or not scores:
        return None
    orders = sorted({t.order_index for t in tiers})
    if len(orders) != 3:
        return None
    t0, t1, t2 = (_tier_avg(scores, o) for o in orders)
    by_order = sorted(levels, key=lambda lv: lv.order_index)
    if t2 >= 3:
        return by_order[4].id
    if t1 >= 4:
        return by_order[3].id
    if t1 >= 3:
        return by_order[2].id
    if t0 >= 3.4:
        return by_order[1].id
    return by_order[0].id


def overall_avg(scores: list["RegistrationAssessmentScore"]) -> float | None:
    if not scores:
        return None
    return round(sum(s.score for s in scores) / len(scores), 1)


async def upsert_assessment(
    db: AsyncSession, athlete_id: uuid.UUID, body: AssessmentIn, assessed_by: uuid.UUID | None
) -> Athlete:
    athlete = await _lock_admin_athlete(db, athlete_id)
    if stage_of(athlete) not in ("asesmen", "keputusan"):
        raise AppException(
            "REGISTRATION_STAGE_INVALID", "Asesmen hanya bisa diisi pada tahap asesmen atau keputusan.", 409
        )
    eligible = await _eligible_materials_map(db)
    requested = {s.material_id for s in body.scores}
    already_saved_ids = {s.material_id for s in athlete.assessment.scores} if athlete.assessment else set()
    missing = requested - set(eligible.keys())
    if missing:
        # Contract: a material already in this athlete's saved assessment may be
        # re-saved even if its tier was deactivated meanwhile — only brand-new
        # materials require an active tier. The material itself must still be
        # active and under Teknik/Trik either way.
        resaved_missing = missing & already_saved_ids
        if resaved_missing:
            eligible_any_tier = await _eligible_materials_map(db, active_tiers_only=False)
            still_invalid = resaved_missing - set(eligible_any_tier.keys())
            missing = (missing - resaved_missing) | still_invalid
            eligible.update({mid: eligible_any_tier[mid] for mid in resaved_missing - still_invalid})
    if missing:
        raise AppException(
            "ASSESSMENT_MATERIAL_INVALID", "Ada trik yang tidak dikenal, tidak aktif, atau bukan Teknik/Trik.", 422
        )

    coach = athlete.trial_coach
    assessment = athlete.assessment
    is_new = assessment is None
    if is_new:
        assessment = RegistrationAssessment(id=uuid.uuid4(), athlete_id=athlete.id, note=body.note)
        try:
            async with db.begin_nested():
                db.add(assessment)
                await db.flush()
        except IntegrityError as e:
            if not is_unique_violation(e):
                raise
            # Another request won the unique(athlete_id) race first (both calls
            # found no existing assessment under the same athlete lock window);
            # fall back to the row it created instead of a second insert.
            assessment = (
                await db.execute(select(RegistrationAssessment).where(RegistrationAssessment.athlete_id == athlete.id))
            ).scalar_one()
            is_new = False

    assessment.coach_id = coach.id if coach else None
    assessment.coach_name = coach.user.name if coach and coach.user else None
    assessment.gear_safe = body.gear_safe
    assessment.note = body.note
    assessment.assessed_by = assessed_by
    assessment.assessed_at = _now()

    if not is_new:
        await db.execute(
            delete(RegistrationAssessmentScore).where(RegistrationAssessmentScore.assessment_id == assessment.id)
        )
        await db.flush()
    for i, s in enumerate(body.scores):
        m, tier, _sub, _top = eligible[s.material_id]
        db.add(RegistrationAssessmentScore(
            id=uuid.uuid4(), assessment_id=assessment.id, material_id=m.id, material_name=m.name,
            tier_name=tier.name, tier_order=tier.order_index, score=s.score, position=i,
        ))
    await db.commit()
    return await _reload(db, athlete.id)


def _next_weekday_on_or_after(start: date, weekday: int) -> date:
    delta = (weekday - start.weekday()) % 7
    return start + timedelta(days=delta)


def _first_session_from_slots(
    all_slots: list[ProgramSlot], level_id: uuid.UUID
) -> tuple[ProgramSlot | None, date | None]:
    """Pure: earliest date >= tomorrow of a slot whose class_level_id is
    `level_id` or NULL (every-level). Shared by _first_session (decision,
    one program at a time) and the per-level `options` preview in
    _placement_out (all active levels, zero extra queries)."""
    candidates = [s for s in all_slots if s.class_level_id in (None, level_id)]
    if not candidates:
        return None, None
    tomorrow = club_today() + timedelta(days=1)
    ranked = sorted(
        ((_next_weekday_on_or_after(tomorrow, s.weekday), s.start_time, str(s.id), s) for s in candidates),
        key=lambda c: (c[0], c[1], c[2]),
    )
    best = ranked[0]
    return best[3], best[0]


async def _first_session(
    db: AsyncSession, program_id: uuid.UUID, level_id: uuid.UUID
) -> tuple[ProgramSlot | None, date | None]:
    """Tahap B §API decision: earliest date >= tomorrow of a slot of the program
    whose class_level_id is `level_id` or NULL (venue any); (None, None) when none."""
    slots = (
        await db.execute(
            select(ProgramSlot).where(ProgramSlot.program_id == program_id, ProgramSlot.is_active.is_(True))
        )
    ).scalars().all()
    return _first_session_from_slots(list(slots), level_id)


async def save_decision(
    db: AsyncSession, athlete_id: uuid.UUID, body: DecisionIn, decided_by: uuid.UUID | None
) -> Athlete:
    athlete = await _lock_admin_athlete(db, athlete_id)
    if athlete.decision is not None:
        raise AppException("ALREADY_DECIDED", "Keputusan untuk pendaftaran ini sudah disimpan.", 409)
    if stage_of(athlete) != "keputusan":
        raise AppException(
            "REGISTRATION_STAGE_INVALID", "Keputusan hanya bisa disimpan pada tahap keputusan.", 409
        )
    athlete.decision = body.decision
    athlete.decision_note = body.note
    if body.decision == "terima":
        level = await db.get(ClassLevel, body.level_id)
        if level is None or not level.is_active:
            raise AppException("REGISTRATION_LEVEL_INVALID", "Level tidak ditemukan atau tidak aktif.", 422)
        # Owner decision (Kelas + Anggota Tahap 1): a "Diterima" into a level
        # already at/over capacity still goes through — no 409 here, unlike
        # Anggota's own level move. The club would rather place the child
        # and watch it on Anggota's "Perlu tindakan" (over_capacity) than
        # block an acceptance on a seat count.
        athlete.decision_level_id = level.id
        athlete.decision_reason = None
        slot, d = await _first_session(db, athlete.program_id, level.id)
        athlete.first_slot_id = slot.id if slot else None
        athlete.first_session_date = d
    else:
        athlete.decision_level_id = None
        athlete.decision_reason = body.reason
        athlete.first_slot_id = None
        athlete.first_session_date = None
    athlete.decided_at = _now()
    athlete.decided_by = decided_by
    await db.commit()
    return await _reload(db, athlete.id)


async def publish_report(db: AsyncSession, athlete_id: uuid.UUID) -> Athlete:
    athlete = await _lock_admin_athlete(db, athlete_id)
    if athlete.report_published_at is not None:
        raise AppException("REPORT_ALREADY_PUBLISHED", "Laporan sudah dikirim ke akun orang tua.", 409)
    if athlete.decision is None:
        raise AppException("REGISTRATION_STAGE_INVALID", "Keputusan belum disimpan.", 409)
    athlete.report_published_at = _now()
    if athlete.decision == "terima":
        # Kelas + Anggota Tahap 1 (contract decision 1): a member is active
        # the moment Tahap B accepts them — no separate "accepted" status.
        # Capacity is not re-checked here either (see save_decision): the
        # level was already chosen, over capacity or not, at decision time.
        athlete.status = "active"
        athlete.level_id = athlete.decision_level_id
    else:
        athlete.status = "declined"
    await db.commit()
    return await _reload(db, athlete.id)


async def set_report_called(db: AsyncSession, athlete_id: uuid.UUID, body: ReportCalledIn) -> Athlete:
    athlete = await _admin_athlete(db, athlete_id)
    if athlete.report_published_at is None:
        raise AppException("REGISTRATION_STAGE_INVALID", "Laporan belum dikirim.", 409)
    athlete.report_called = body.called
    await db.commit()
    return await _reload(db, athlete.id)


def class_schedule_text(program: Program, level_id: uuid.UUID, venues: dict[uuid.UUID, str]) -> str:
    """Like schedule_text, but only slots for `level_id` or every-level (NULL) slots."""
    groups: dict[tuple, list[int]] = defaultdict(list)
    for slot in program.slots:
        if slot.class_level_id not in (None, level_id):
            continue
        key = (slot.start_time, slot.end_time, venues.get(slot.venue_id) if slot.venue_id else None)
        if slot.weekday not in groups[key]:
            groups[key].append(slot.weekday)
    if not groups:
        return "Jadwal disepakati bersama coach" if program.kind == "private" else "Jadwal diumumkan"
    parts = []
    for (start, end, venue), days in sorted(groups.items(), key=lambda kv: (min(kv[1]), kv[0][0])):
        names = [DAYS[d] for d in sorted(days)]
        when = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]
        parts.append(" · ".join(x for x in (when, f"{_hhmm(start)}–{_hhmm(end)}", venue) if x))
    return "; ".join(parts)


async def _assessment_out(db: AsyncSession, athlete: Athlete) -> AssessmentOut | None:
    assessment = athlete.assessment
    if assessment is None:
        return None
    tiers = await _active_tiers(db)
    levels = await _active_levels(db)
    suggested_id = suggested_level_id(assessment.scores, tiers, levels)
    suggested = None
    if suggested_id is not None:
        lv = next((lv for lv in levels if lv.id == suggested_id), None)
        suggested = LevelRef(id=lv.id, name=lv.name) if lv else None
    return AssessmentOut(
        coach_name=assessment.coach_name, gear_safe=assessment.gear_safe, note=assessment.note,
        assessed_at=assessment.assessed_at, avg=overall_avg(assessment.scores), suggested_level=suggested,
        scores=[
            AssessmentScoreOut(material_id=s.material_id, name=s.material_name, tier_name=s.tier_name, score=s.score)
            for s in assessment.scores
        ],
    )


async def _placement_out(
    db: AsyncSession, athlete: Athlete, stage: str, venues: dict[uuid.UUID, str]
) -> PlacementOut | None:
    """Present once an assessment exists (stage keputusan onward); fields fill in as decided/published."""
    if athlete.assessment is None:
        return None
    decision = athlete.decision
    level = None
    if decision == "terima" and athlete.decision_level is not None:
        level = LevelRef(id=athlete.decision_level.id, name=athlete.decision_level.name)
    first_session = None
    if athlete.first_session_date is not None and athlete.first_slot is not None:
        slot = athlete.first_slot
        first_session = FirstSessionOut(
            date=athlete.first_session_date, start=slot.start_time, end=slot.end_time,
            venue=venues.get(slot.venue_id) if slot.venue_id else None,
        )
    class_schedule = None
    if decision == "terima" and athlete.decision_level_id is not None and athlete.program is not None:
        class_schedule = class_schedule_text(athlete.program, athlete.decision_level_id, venues)
    level_change = None
    if level is not None and athlete.former_member and athlete.former_level is not None:
        if athlete.decision_level.order_index == athlete.former_level.order_index:
            level_change = "tetap"
        elif athlete.decision_level.order_index > athlete.former_level.order_index:
            level_change = "naik"
        else:
            level_change = "turun"

    # Step 4 preview, one entry per active level — same helpers as decision
    # time, computed against the slots already loaded on athlete.program (no
    # query per level); kept (harmlessly) after a decision is saved too.
    # (athlete.program.slots is already active-only — a deactivated slot
    # must never offer a first session, kontrak kelola-pelatihan-v7.md §0
    # follow-up review, 24 Des 2026.)
    program_slots = list(athlete.program.slots) if athlete.program is not None else []
    options = []
    for lv in await _active_levels(db):
        lv_slot, lv_date = _first_session_from_slots(program_slots, lv.id)
        lv_first_session = None
        if lv_slot is not None and lv_date is not None:
            lv_first_session = FirstSessionOut(
                date=lv_date, start=lv_slot.start_time, end=lv_slot.end_time,
                venue=venues.get(lv_slot.venue_id) if lv_slot.venue_id else None,
            )
        options.append(PlacementOptionOut(
            level_id=lv.id,
            class_schedule=class_schedule_text(athlete.program, lv.id, venues) if athlete.program else None,
            first_session=lv_first_session,
        ))

    return PlacementOut(
        decision=decision, level=level, reason=athlete.decision_reason if decision == "tolak" else None,
        note=athlete.decision_note, first_session=first_session, class_schedule=class_schedule,
        report_published_at=athlete.report_published_at, report_called=athlete.report_called,
        level_change=level_change, options=options,
    )
