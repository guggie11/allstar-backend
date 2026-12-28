"""Honor Tahap 1 (kontrak honor-tahap1.md): service layer.

Period algorithm (contract §Data, documented here since this is the one
place every endpoint relies on it):

  bulanan     — the cutoff is a day-of-month (tgl25/tgl20/akhir). A period
                runs from the day AFTER the previous month's cutoff day
                through this month's cutoff day. `target <= this month's
                cutoff` -> target is inside the period ending there;
                otherwise it is inside the period ending at NEXT month's
                cutoff.
  mingguan/
  duamingguan — the cutoff is a weekday (jumat/sabtu/minggu). Periods are
                fixed 7- or 14-day blocks, each ending on that weekday,
                anchored so one period boundary falls on the first
                occurrence of the cutoff weekday at or after the
                settings version's own `effective_from`. Every later
                period is exactly `length` days after the previous one —
                effective_from never needs to BE on the cutoff weekday
                itself for this to line up.

`next_period_start` is always `period.end + 1 day` for every cycle: periods
are contiguous by construction, so there is no cycle-specific special case
for "what comes after this period".
"""
import uuid
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.registration.service import club_today
from app.core.exceptions import AppException
from app.core.payroll_seed import NO_CATALOG_RATE
from app.models.coach import CoachProfile
from app.models.payroll import (
    MONTHLY_CUTOFFS,
    MONTHLY_PAYDAYS,
    WEEKLY_CUTOFFS,
    WEEKLY_PAYDAYS,
    PayrollComponent,
    PayrollContract,
    PayrollContractComponent,
    PayrollSettings,
)
from app.models.rbac import Permission, Role, RolePermission, UserRole
from app.models.staff import StaffMember
from app.schemas.payroll import (
    MAX_RUPIAH,
    ComponentOut,
    ContractComponentOut,
    ContractIn,
    ContractOut,
    ContractSummaryOut,
    ContractVersionOut,
    PeriodOut,
    SettingsIn,
    SettingsOut,
    SettingsVersionOut,
)

#: The very first settings version, seeded once on a fresh install so
#: `GET /payroll/settings` never has nothing to return (contract §Data
#: default: bulanan / tgl25 / tgl31). Far enough in the past that it is
#: always "current" until the club schedules its own first change.
_EPOCH = date(2020, 1, 1)

_WEEKDAY_NUM = {"senin": 0, "selasa": 1, "rabu": 2, "kamis": 3, "jumat": 4, "sabtu": 5, "minggu": 6}

#: schemeOf's "varb" set (design CoachManagement.dc.html) — components
#: whose mere presence (alongside gp) makes the scheme CAMPURAN rather than
#: GAJI TETAP. tj (Tunjangan Head Coach) is deliberately NOT in this set,
#: matching the design: gp+tj alone is still GAJI TETAP.
_VARIABLE_CODES = {"s2", "s3", "lb", "pv", "as", "tr", "ev"}


def _error(code: str, message: str, status: int, details: list[str] | None = None) -> AppException:
    return AppException(code=code, message=message, status_code=status, details=details)


def _validation(message: str, details: list[str] | None = None) -> AppException:
    return _error("VALIDATION_ERROR", message, 422, details)


# ═══════════════════════════════════════════════════════════════════════════
# Period algorithm
# ═══════════════════════════════════════════════════════════════════════════


def _last_day_of_month(year: int, month: int) -> date:
    if month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


def _monthly_cutoff_day(cutoff: str, year: int, month: int) -> int:
    if cutoff == "tgl25":
        return 25
    if cutoff == "tgl20":
        return 20
    if cutoff == "akhir":
        return _last_day_of_month(year, month).day
    raise _validation("Tutup hitung bulanan tidak dikenal.")


def _monthly_period(cutoff: str, target: date) -> tuple[date, date]:
    y, m = target.year, target.month
    cutoff_this = date(y, m, _monthly_cutoff_day(cutoff, y, m))
    if target <= cutoff_this:
        end = cutoff_this
        py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
        start = date(py, pm, _monthly_cutoff_day(cutoff, py, pm)) + timedelta(days=1)
    else:
        start = cutoff_this + timedelta(days=1)
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        end = date(ny, nm, _monthly_cutoff_day(cutoff, ny, nm))
    return start, end


def _first_on_or_after(d: date, weekday: int) -> date:
    return d + timedelta(days=(weekday - d.weekday()) % 7)


def _weekly_period(cycle: str, cutoff: str, effective_from: date, target: date) -> tuple[date, date]:
    length = 7 if cycle == "mingguan" else 14
    weekday = _WEEKDAY_NUM[cutoff]
    anchor_end = _first_on_or_after(effective_from, weekday)
    offset = (target - anchor_end).days
    # Ceiling division (works for negative offset too): the smallest period
    # boundary index whose end is >= target, since periods are contiguous
    # `length`-day blocks each ending on the cutoff weekday.
    idx = -(-offset // length)
    end = anchor_end + timedelta(days=idx * length)
    start = end - timedelta(days=length - 1)
    return start, end


def period_for(cycle: str, cutoff: str, effective_from: date, target: date) -> tuple[date, date]:
    """The (start, end) of the period that `target` falls inside, for a
    settings version with this cycle/cutoff, versioned from `effective_from`.
    """
    if cycle == "bulanan":
        return _monthly_period(cutoff, target)
    return _weekly_period(cycle, cutoff, effective_from, target)


def payday_for(cycle: str, payday: str, period_end: date) -> date:
    """The pay date for a period ending on `period_end` (contract §Data)."""
    if cycle == "bulanan":
        y, m = period_end.year, period_end.month
        if payday == "tgl1":
            ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
            return date(ny, nm, 1)
        day = 31 if payday == "tgl31" else 28
        return date(y, m, min(day, _last_day_of_month(y, m).day))
    weekday = _WEEKDAY_NUM[payday]
    return _first_on_or_after(period_end + timedelta(days=1), weekday)


def next_period_start(period_end: date) -> date:
    return period_end + timedelta(days=1)


def _validate_cycle_cutoff_payday(cycle: str, cutoff: str, payday: str) -> None:
    if cycle == "bulanan":
        if cutoff not in MONTHLY_CUTOFFS:
            raise _validation(f"Tutup hitung {cutoff!r} tidak berlaku untuk siklus bulanan.")
        if payday not in MONTHLY_PAYDAYS:
            raise _validation(f"Hari bayar {payday!r} tidak berlaku untuk siklus bulanan.")
    else:
        if cutoff not in WEEKLY_CUTOFFS:
            raise _validation(f"Tutup hitung {cutoff!r} tidak berlaku untuk siklus {cycle}.")
        if payday not in WEEKLY_PAYDAYS:
            raise _validation(f"Hari bayar {payday!r} tidak berlaku untuk siklus {cycle}.")


# ═══════════════════════════════════════════════════════════════════════════
# Permissions / actor helpers
# ═══════════════════════════════════════════════════════════════════════════


async def has_permission(db: AsyncSession, user_id: uuid.UUID, slug: str) -> bool:
    roles = (
        await db.execute(
            select(Role).join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user_id, Role.is_active.is_(True))
        )
    ).scalars().all()
    if any(r.slug == "super-admin" for r in roles):
        return True
    row = (
        await db.execute(
            select(Permission.id)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .join(Role, Role.id == RolePermission.role_id)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user_id, Permission.slug == slug)
        )
    ).first()
    return row is not None


async def is_self(db: AsyncSession, user_id: uuid.UUID, person_type: str, person_id: uuid.UUID) -> bool:
    if person_type == "coach":
        row = await db.get(CoachProfile, person_id)
        return row is not None and row.user_id == user_id
    row = await db.get(StaffMember, person_id)
    return row is not None and row.user_id == user_id


def _mask(number: str | None) -> str | None:
    if not number:
        return number
    return f"····{number[-4:]}" if len(number) > 4 else f"····{number}"


# ═══════════════════════════════════════════════════════════════════════════
# Settings
# ═══════════════════════════════════════════════════════════════════════════


async def _ensure_default_settings(db: AsyncSession) -> None:
    exists = (await db.execute(select(PayrollSettings.id).limit(1))).first()
    if exists is None:
        db.add(PayrollSettings(
            id=uuid.uuid4(), cycle="bulanan", cutoff="tgl25", payday="tgl31", effective_from=_EPOCH,
        ))
        await db.commit()


async def _all_settings(db: AsyncSession) -> list[PayrollSettings]:
    return list(
        (
            await db.execute(select(PayrollSettings).order_by(PayrollSettings.effective_from.desc()))
        ).scalars().all()
    )


def _settings_version_out(row: PayrollSettings) -> SettingsVersionOut:
    return SettingsVersionOut(
        id=row.id, cycle=row.cycle, cutoff=row.cutoff, payday=row.payday,
        effective_from=row.effective_from, created_at=row.created_at,
    )


async def get_settings(db: AsyncSession) -> SettingsOut:
    await _ensure_default_settings(db)
    today = club_today()
    versions = await _all_settings(db)
    past = [v for v in versions if v.effective_from <= today]
    current = max(past, key=lambda v: v.effective_from)
    scheduled = next((v for v in versions if v.effective_from > today), None)

    start, end = period_for(current.cycle, current.cutoff, current.effective_from, today)
    payday = payday_for(current.cycle, current.payday, end)
    return SettingsOut(
        current=_settings_version_out(current),
        scheduled=_settings_version_out(scheduled) if scheduled else None,
        current_period=PeriodOut(start=start, end=end, payday=payday),
        next_period_start=next_period_start(end),
    )


async def update_settings(db: AsyncSession, payload: SettingsIn, actor_id: uuid.UUID | None) -> SettingsOut:
    """A change takes effect at the start of the NEXT period, computed from
    the CURRENT version (contract §Data: "a change applies from the next
    period"). Any version still scheduled (effective_from in the future) is
    replaced — only one change can be pending at a time, same "at most one
    scheduled" spirit as finance tariffs, documented here since the
    contract does not spell out what a second change-before-it-takes-effect
    should do.
    """
    _validate_cycle_cutoff_payday(payload.cycle, payload.cutoff, payload.payday)
    await _ensure_default_settings(db)
    today = club_today()
    versions = await _all_settings(db)
    past = [v for v in versions if v.effective_from <= today]
    current = max(past, key=lambda v: v.effective_from)

    _, end = period_for(current.cycle, current.cutoff, current.effective_from, today)
    target_from = next_period_start(end)

    if (
        current.cycle == payload.cycle and current.cutoff == payload.cutoff
        and current.payday == payload.payday
    ):
        raise _validation("Belum ada perubahan.")

    for v in versions:
        if v.effective_from > today:
            await db.delete(v)

    db.add(PayrollSettings(
        id=uuid.uuid4(), cycle=payload.cycle, cutoff=payload.cutoff, payday=payload.payday,
        effective_from=target_from, created_by=actor_id,
    ))
    await db.commit()
    return await get_settings(db)


# ═══════════════════════════════════════════════════════════════════════════
# Components
# ═══════════════════════════════════════════════════════════════════════════


async def _used_counts(db: AsyncSession) -> dict[str, int]:
    """DIPAKAI n ORANG: the number of distinct current-contract people using
    each code (current = the contract version active as of today's period,
    one per person — not every historical version, which would over-count).
    """
    settings = await get_settings(db)
    today_start = settings.current_period.start

    counts: dict[str, int] = {}
    for person_id_col, model in ((PayrollContract.coach_profile_id, "coach"), (PayrollContract.staff_member_id, "staff")):
        rows = (
            await db.execute(
                select(PayrollContract)
                .where(person_id_col.is_not(None), PayrollContract.effective_from <= today_start)
                .options(selectinload(PayrollContract.components))
                .order_by(person_id_col, PayrollContract.effective_from.desc())
            )
        ).scalars().all()
        seen_person: set[uuid.UUID] = set()
        for row in rows:
            pid = row.coach_profile_id if model == "coach" else row.staff_member_id
            if pid in seen_person:
                continue
            seen_person.add(pid)
            for comp in row.components:
                counts[comp.code] = counts.get(comp.code, 0) + 1
    return counts


async def list_components(db: AsyncSession) -> list[ComponentOut]:
    rows = (
        await db.execute(select(PayrollComponent).order_by(PayrollComponent.order_index))
    ).scalars().all()
    used = await _used_counts(db)
    return [
        ComponentOut(
            code=r.code, name=r.name, type=r.type, unit=r.unit, source=r.source,
            audience=r.audience, default_rate=r.default_rate, order_index=r.order_index,
            used_count=used.get(r.code, 0),
        )
        for r in rows
    ]


async def update_component_rate(db: AsyncSession, code: str, default_rate: int | None) -> ComponentOut:
    row = await db.get(PayrollComponent, code)
    if row is None:
        raise _error("PAYROLL_COMPONENT_NOT_FOUND", "Komponen tidak ditemukan.", 404)
    if code in NO_CATALOG_RATE:
        raise _validation(f"Komponen {code!r} tidak punya tarif bawaan (diisi manual per kontrak).")
    if row.type == "PERSEN" and default_rate is not None and not (0 <= default_rate <= 100):
        raise _validation("Persen harus antara 0 dan 100.")
    row.default_rate = default_rate
    await db.commit()
    components = await list_components(db)
    return next(c for c in components if c.code == code)


# ═══════════════════════════════════════════════════════════════════════════
# Contracts
# ═══════════════════════════════════════════════════════════════════════════


def _scheme_of(codes: set[str]) -> str:
    if not codes:
        return "BELUM DIATUR"
    gp = "gp" in codes
    varb = bool(codes & _VARIABLE_CODES)
    if gp and varb:
        return "CAMPURAN"
    if gp:
        return "GAJI TETAP"
    return "PER SESI"  # caller overrides to "PER EVENT" for staff


async def _get_person(db: AsyncSession, person_type: str, person_id: uuid.UUID):
    if person_type == "coach":
        row = await db.get(CoachProfile, person_id)
        if row is None:
            raise _error("PAYROLL_PERSON_NOT_FOUND", "Coach tidak ditemukan.", 404)
        return row
    if person_type == "staff":
        row = await db.get(StaffMember, person_id)
        if row is None:
            raise _error("PAYROLL_PERSON_NOT_FOUND", "Pegawai tidak ditemukan.", 404)
        return row
    raise _validation("Jenis orang tidak dikenal.")


def _person_filter(person_type: str, person_id: uuid.UUID):
    if person_type == "coach":
        return PayrollContract.coach_profile_id == person_id
    return PayrollContract.staff_member_id == person_id


async def _versions_of(db: AsyncSession, person_type: str, person_id: uuid.UUID) -> list[PayrollContract]:
    return list(
        (
            await db.execute(
                select(PayrollContract)
                .where(_person_filter(person_type, person_id))
                .options(selectinload(PayrollContract.components))
                .order_by(PayrollContract.effective_from.desc())
            )
        ).scalars().all()
    )


async def _component_catalog(db: AsyncSession) -> dict[str, PayrollComponent]:
    rows = (await db.execute(select(PayrollComponent))).scalars().all()
    return {r.code: r for r in rows}


def _version_out(
    version: PayrollContract, catalog: dict[str, PayrollComponent], person_type: str, show_bank: bool,
) -> ContractVersionOut:
    codes = {c.code for c in version.components}
    scheme = _scheme_of(codes)
    if scheme == "PER SESI" and person_type == "staff":
        scheme = "PER EVENT"

    comp_out = []
    for c in sorted(version.components, key=lambda c: catalog[c.code].order_index if c.code in catalog else 0):
        cat = catalog.get(c.code)
        if cat is None:
            continue
        amount = c.amount if c.amount is not None else cat.default_rate
        source = "khusus" if c.amount is not None else "tarif bawaan"
        comp_out.append(ContractComponentOut(
            code=c.code, name=cat.name, type=cat.type, unit=cat.unit, audience=cat.audience,
            amount=amount, source=source,
        ))

    number = version.bank_account_number if show_bank else _mask(version.bank_account_number)
    return ContractVersionOut(
        id=version.id, kind=version.kind, contract_until=version.contract_until,
        bank_name=version.bank_name, bank_account_number=number,
        bank_account_holder=version.bank_account_holder, note=version.note,
        effective_from=version.effective_from, scheme=scheme, components=comp_out,
    )


async def get_contract(
    db: AsyncSession, person_type: str, person_id: uuid.UUID, *, show_bank: bool,
) -> ContractOut:
    person = await _get_person(db, person_type, person_id)
    name = person.user.name if person_type == "coach" else person.name

    settings = await get_settings(db)
    today_start = settings.current_period.start

    versions = await _versions_of(db, person_type, person_id)
    catalog = await _component_catalog(db)

    past = [v for v in versions if v.effective_from <= today_start]
    current = max(past, key=lambda v: v.effective_from) if past else None
    scheduled = next((v for v in versions if v.effective_from > today_start), None)

    return ContractOut(
        person_type=person_type, person_id=person_id, name=name,
        current=_version_out(current, catalog, person_type, show_bank) if current else None,
        scheduled=_version_out(scheduled, catalog, person_type, show_bank) if scheduled else None,
        next_period_start=settings.next_period_start,
        is_first=not versions,
    )


_RUPIAH_TYPES = {"TETAP", "SATUAN", "BONUS", "POTONGAN"}


def _validate_component(
    comp_in, catalog: dict[str, PayrollComponent], person_type: str, position: str | None, seen: set[str],
) -> None:
    cat = catalog.get(comp_in.code)
    if cat is None:
        raise _validation(f"Komponen {comp_in.code!r} tidak dikenal.")
    if comp_in.code in seen:
        raise _validation(f"Komponen {comp_in.code!r} dobel.")
    seen.add(comp_in.code)
    if cat.audience == "coach" and person_type != "coach":
        raise _validation(f"Komponen {cat.name!r} hanya untuk coach.")
    if comp_in.code == "tj" and position != "head_coach":
        raise _validation("Tunjangan Head Coach hanya untuk posisi Head Coach.")
    if comp_in.code == "gp":
        if comp_in.amount is None or comp_in.amount <= 0:
            raise _validation("Gaji pokok wajib diisi dan harus lebih dari 0.")
        if comp_in.amount > MAX_RUPIAH:
            raise _validation(f"Gaji pokok maksimal Rp {MAX_RUPIAH:,}.".replace(",", "."))
        return
    if comp_in.amount is None:
        return  # null = use the catalog default, always allowed
    if cat.type == "PERSEN":
        if not (0 <= comp_in.amount <= 100):
            raise _validation(f"{cat.name}: persen harus antara 0 dan 100.")
    elif cat.type in _RUPIAH_TYPES and (comp_in.amount < 0 or comp_in.amount > MAX_RUPIAH):
        raise _validation(f"{cat.name}: tarif harus antara 0 dan Rp {MAX_RUPIAH:,}.".replace(",", "."))


async def update_contract(
    db: AsyncSession, person_type: str, person_id: uuid.UUID, payload: ContractIn, actor_id: uuid.UUID | None,
    *, show_bank: bool = False,
) -> ContractOut:
    person = await _get_person(db, person_type, person_id)
    position = person.position if person_type == "coach" else None

    catalog = await _component_catalog(db)
    seen: set[str] = set()
    for comp_in in payload.components:
        _validate_component(comp_in, catalog, person_type, position, seen)

    if payload.bank_account_holder is not None and len(payload.bank_account_holder) > 100:
        raise _validation("Nama pemilik rekening maksimal 100 karakter.")

    settings = await get_settings(db)
    versions = await _versions_of(db, person_type, person_id)
    is_first = not versions
    target_from = settings.current_period.start if is_first else settings.next_period_start

    # `bank_account_number` is full-replace like every other field — EXCEPT
    # when the client omits it entirely from the request body, which only
    # happens when the editor cannot see the full number (payroll.update
    # without payroll.bank.read, FE ContractCard): in that case we must not
    # let an absent field wipe out the stored number, so we carry it over
    # from the person's latest existing version (the one effective now, or
    # else the newest one). An explicit `null` still clears it; an explicit
    # value still replaces it (contract review finding: data-loss bug).
    if "bank_account_number" in payload.model_fields_set:
        bank_account_number = payload.bank_account_number
        if bank_account_number is not None and not (5 <= len(bank_account_number) <= 30):
            raise _validation("Nomor rekening harus 5-30 digit.")
    else:
        today_start = settings.current_period.start
        current_version = next((v for v in versions if v.effective_from <= today_start), None)
        latest_version = current_version or (versions[0] if versions else None)
        bank_account_number = latest_version.bank_account_number if latest_version else None

    existing_same = next((v for v in versions if v.effective_from == target_from), None)
    if existing_same is not None:
        await db.delete(existing_same)
        await db.flush()

    row = PayrollContract(
        id=uuid.uuid4(), kind=payload.kind, contract_until=payload.contract_until,
        bank_name=payload.bank_name, bank_account_number=bank_account_number,
        bank_account_holder=payload.bank_account_holder, note=payload.note,
        effective_from=target_from, created_by=actor_id,
        coach_profile_id=person_id if person_type == "coach" else None,
        staff_member_id=person_id if person_type == "staff" else None,
    )
    db.add(row)
    await db.flush()
    for comp_in in payload.components:
        db.add(PayrollContractComponent(contract_id=row.id, code=comp_in.code, amount=comp_in.amount))
    await db.commit()

    return await get_contract(db, person_type, person_id, show_bank=show_bank)


async def list_contract_summaries(db: AsyncSession, person_type: str) -> list[ContractSummaryOut]:
    settings = await get_settings(db)
    today_start = settings.current_period.start

    if person_type == "coach":
        people = (await db.execute(select(CoachProfile))).scalars().all()
        names = {p.id: p.user.name for p in people}
    else:
        people = (await db.execute(select(StaffMember))).scalars().all()
        names = {p.id: p.name for p in people}

    out: list[ContractSummaryOut] = []
    for person in people:
        versions = await _versions_of(db, person_type, person.id)
        past = [v for v in versions if v.effective_from <= today_start]
        current = max(past, key=lambda v: v.effective_from) if past else None
        if current is None:
            out.append(ContractSummaryOut(
                person_id=person.id, name=names[person.id], scheme="BELUM DIATUR",
                kind=None, contract_until=None,
            ))
            continue
        codes = {c.code for c in current.components}
        scheme = _scheme_of(codes)
        if scheme == "PER SESI" and person_type == "staff":
            scheme = "PER EVENT"
        out.append(ContractSummaryOut(
            person_id=person.id, name=names[person.id], scheme=scheme,
            kind=current.kind, contract_until=current.contract_until,
        ))
    out.sort(key=lambda r: r.name)
    return out
