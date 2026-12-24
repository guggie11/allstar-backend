"""Keuangan Tahap 1 — Tarif (kontrak tarif.md): service layer.

Status is always computed, never stored (contract §Domain):
  TERJADWAL  — effective_month > the current WIB month, not cancelled.
  BERLAKU    — the latest non-cancelled version with effective_month <=
               the current WIB month (there is at most one).
  SELESAI    — any other non-cancelled version (superseded by a later one).
  DIBATALKAN — cancelled_at is set (only ever reachable from TERJADWAL).
"""
import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.registration.service import club_today
from app.core.exceptions import AppException
from app.models.finance import FinanceTariffPrice, FinanceTariffVersion
from app.models.notification import Notification
from app.models.registration import Athlete
from app.models.training import ClassLevel, Program
from app.schemas.finance import (
    FeesIn,
    FeesOut,
    KpiOut,
    PairOut,
    TariffScheduleIn,
    TariffsOut,
    VersionOut,
)

_MONTHS_ID = (
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
)


def _month_label(d: date) -> str:
    return f"{_MONTHS_ID[d.month - 1]} {d.year}"


def month_start(d: date) -> date:
    return d.replace(day=1)


def _add_months(d: date, n: int) -> date:
    month_index = (d.month - 1) + n
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, 1)


def effective_options(today: date, has_version: bool) -> list[date]:
    """The months the "Berlaku mulai" select may offer (contract §Domain).

    Normal rule: the 1st of the next 3 months whose start is at least 30
    days after today. First-setup exception: when no version exists yet at
    all, the current month and next month are ALSO offered — on top of,
    not instead of, the normal 3 — so the very first tariff can start
    immediately or next month instead of waiting a month out (contract:
    "first tariff for Feb 2027 can be set now").
    """
    threshold = today + timedelta(days=30)
    found: list[date] = []
    probe = month_start(today)
    while len(found) < 3:
        if probe >= threshold:
            found.append(probe)
        probe = _add_months(probe, 1)

    options = list(found)
    if not has_version:
        this_month = month_start(today)
        next_month = _add_months(this_month, 1)
        for extra in (this_month, next_month):
            if extra not in options:
                options.append(extra)
    return sorted(set(options))


async def _all_versions(db: AsyncSession) -> list[FinanceTariffVersion]:
    return list(
        (
            await db.execute(
                select(FinanceTariffVersion)
                .options(selectinload(FinanceTariffVersion.prices))
                .order_by(FinanceTariffVersion.effective_month.desc())
            )
        ).scalars().all()
    )


def _classify(
    versions: list[FinanceTariffVersion], today_month: date,
) -> tuple[FinanceTariffVersion | None, FinanceTariffVersion | None, dict[uuid.UUID, str]]:
    non_cancelled_past = [v for v in versions if v.cancelled_at is None and v.effective_month <= today_month]
    current = max(non_cancelled_past, key=lambda v: v.effective_month) if non_cancelled_past else None
    scheduled = next(
        (v for v in versions if v.cancelled_at is None and v.effective_month > today_month), None,
    )
    statuses: dict[uuid.UUID, str] = {}
    for v in versions:
        if v.cancelled_at is not None:
            statuses[v.id] = "DIBATALKAN"
        elif current is not None and v.id == current.id:
            statuses[v.id] = "BERLAKU"
        elif v.effective_month > today_month:
            statuses[v.id] = "TERJADWAL"
        else:
            statuses[v.id] = "SELESAI"
    return current, scheduled, statuses


async def _open_pairs(db: AsyncSession) -> list[tuple[Program, ClassLevel]]:
    """(program, class level) pairs the program opens for (contract §Domain).

    A pair is open iff the program is billed monthly (contract tarif.md,
    owner fix 25 Des 2026: only Weekday/Weekend/Privat belong in the
    tariff matrix — Fun Holiday and Street Rolling are per-participant
    "biaya lain", and "Latihan bersama semua level" is folded into
    Weekday/Weekend, not billed on its own, despite being `kind='regular'`
    — hence a dedicated `billed_monthly` flag rather than deriving from
    `kind`), the class level is one of the program's explicit `levels`
    (training_program_levels), and both sides are active. An empty
    `program.levels` means the program lists no classes at all — nothing is
    open for it; `training_program_levels` is the one explicit allow-list
    this schema has (ProgramSlot's NULL class_level_id is a different,
    narrower thing: "combined with whichever levels the program already
    allows", not "every level in the system" — see models/training.py).
    """
    programs = (
        await db.execute(
            select(Program)
            .where(Program.is_active.is_(True), Program.billed_monthly.is_(True))
            .order_by(Program.order_index, Program.name)
        )
    ).scalars().all()
    pairs: list[tuple[Program, ClassLevel]] = []
    for p in programs:
        for lv in p.levels:
            if lv.is_active:
                pairs.append((p, lv))
    return pairs


async def _active_counts(db: AsyncSession) -> dict[tuple[uuid.UUID, uuid.UUID], int]:
    rows = (
        await db.execute(
            select(Athlete.program_id, Athlete.level_id).where(
                Athlete.status == "active", Athlete.level_id.is_not(None),
            )
        )
    ).all()
    counts: dict[tuple[uuid.UUID, uuid.UUID], int] = {}
    for program_id, level_id in rows:
        key = (program_id, level_id)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _price_map(version: FinanceTariffVersion | None) -> dict[tuple[uuid.UUID, uuid.UUID], int]:
    if version is None:
        return {}
    return {(pr.program_id, pr.class_level_id): pr.amount for pr in version.prices}


def _fees_out(version: FinanceTariffVersion) -> FeesOut:
    return FeesOut(
        privat_sesi=version.fee_privat_sesi, fun_holiday=version.fee_fun_holiday,
        street_rolling=version.fee_street_rolling, denda=version.fee_denda,
    )


def _version_out(version: FinanceTariffVersion, status: str) -> VersionOut:
    return VersionOut(
        id=version.id, effective_month=version.effective_month, status=status,
        fees=_fees_out(version), notify_parents=version.notify_parents,
        notified_count=version.notified_count, created_at=version.created_at,
        cancelled_at=version.cancelled_at, can_cancel=status == "TERJADWAL",
    )


async def get_tariffs(db: AsyncSession) -> TariffsOut:
    today = club_today()
    today_month = month_start(today)
    versions = await _all_versions(db)
    current, scheduled, statuses = _classify(versions, today_month)

    pairs = await _open_pairs(db)
    counts = await _active_counts(db)
    current_prices = _price_map(current)
    scheduled_prices = _price_map(scheduled)

    pair_outs = [
        PairOut(
            program_id=p.id, program_name=p.name, class_level_id=lv.id, class_level_name=lv.name,
            open=True, active_count=counts.get((p.id, lv.id), 0),
            current_price=current_prices.get((p.id, lv.id)), scheduled_price=scheduled_prices.get((p.id, lv.id)),
        )
        for p, lv in pairs
    ]

    active_athletes = sum(counts.values())
    monthly_billing_now = sum(
        current_prices.get((p.id, lv.id), 0) * counts.get((p.id, lv.id), 0) for p, lv in pairs
    )
    avg_per_athlete = monthly_billing_now // active_athletes if active_athletes else 0
    priced = [current_prices[(p.id, lv.id)] for p, lv in pairs if (p.id, lv.id) in current_prices]
    kpis = KpiOut(
        active_athletes=active_athletes, monthly_billing_now=monthly_billing_now,
        avg_per_athlete=avg_per_athlete,
        cheapest_price=min(priced) if priced else None, most_expensive_price=max(priced) if priced else None,
    )

    return TariffsOut(
        current=_version_out(current, statuses[current.id]) if current else None,
        scheduled=_version_out(scheduled, statuses[scheduled.id]) if scheduled else None,
        history=[_version_out(v, statuses[v.id]) for v in versions],
        pairs=pair_outs,
        effective_options=effective_options(today, has_version=bool(versions)),
        kpis=kpis,
    )


async def price_for(db: AsyncSession, program_id: uuid.UUID, class_level_id: uuid.UUID, month: date) -> int | None:
    """Current tariff lookup helper for later stages (contract §Domain)."""
    target_month = month_start(month)
    version = (
        await db.execute(
            select(FinanceTariffVersion)
            .where(FinanceTariffVersion.cancelled_at.is_(None), FinanceTariffVersion.effective_month <= target_month)
            .options(selectinload(FinanceTariffVersion.prices))
            .order_by(FinanceTariffVersion.effective_month.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if version is None:
        return None
    for pr in version.prices:
        if pr.program_id == program_id and pr.class_level_id == class_level_id:
            return pr.amount
    return None


def _conflict(message: str) -> AppException:
    return AppException("TARIFF_SCHEDULE_CONFLICT", message, 409)


def _validation(message: str, details: list[str] | None = None) -> AppException:
    return AppException("VALIDATION_ERROR", message, 422, details=details)


#: Arbitrary constant for pg_advisory_xact_lock (contract: "at most ONE
#: scheduled version at a time"). The two reads in schedule_tariff
#: (_classify's "is anything already scheduled" + the insert that follows)
#: are not otherwise atomic: two requests can both see "nothing scheduled"
#: before either commits. A transaction-scoped Postgres advisory lock
#: serializes every schedule attempt — held until this transaction commits
#: or rolls back, so the second caller blocks, then re-reads and correctly
#: finds the first caller's version already there (contract §Tests: "two
#: concurrent POSTs -> exactly one 201"). SQLite (tests) runs one
#: connection at a time and has no equivalent, so this is a no-op there.
_SCHEDULE_LOCK_KEY = 0x54524946  # "TRIF"


async def _lock_schedule(db: AsyncSession) -> None:
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _SCHEDULE_LOCK_KEY})


async def _notify_affected_families(
    db: AsyncSession, changed: dict[tuple[uuid.UUID, uuid.UUID], tuple[int | None, int]], effective_month: date,
) -> int:
    """One notification per family whose active athlete's pair price
    changed (contract §Domain): lists the child + old -> new + effective
    month. Returns the number of distinct families notified.
    """
    if not changed:
        return 0
    rows = (
        await db.execute(
            select(Athlete).where(
                Athlete.status == "active", Athlete.level_id.is_not(None),
            )
        )
    ).scalars().all()

    by_account: dict[uuid.UUID, list[str]] = {}
    for a in rows:
        key = (a.program_id, a.level_id)
        if key not in changed:
            continue
        old_price, new_price = changed[key]
        old_text = f"Rp {old_price:,}".replace(",", ".") if old_price is not None else "belum ada"
        new_text = f"Rp {new_price:,}".replace(",", ".")
        by_account.setdefault(a.account_id, []).append(f"{a.name}: {old_text} -> {new_text}")

    month_text = _month_label(effective_month)
    for account_id, lines in by_account.items():
        db.add(Notification(
            id=uuid.uuid4(), user_id=account_id, title="Tarif iuran berubah",
            message=f"Mulai {month_text}: " + "; ".join(lines), type="info", link=None,
        ))
    return len(by_account)


async def schedule_tariff(
    db: AsyncSession, payload: TariffScheduleIn, actor_id: uuid.UUID | None,
) -> FinanceTariffVersion:
    await _lock_schedule(db)
    today = club_today()
    today_month = month_start(today)
    versions = await _all_versions(db)
    current, scheduled, _statuses = _classify(versions, today_month)

    if scheduled is not None:
        raise _conflict(f"Batalkan jadwal tarif {_month_label(scheduled.effective_month)} dulu")

    target_month = month_start(payload.effective_month)
    options = effective_options(today, has_version=bool(versions))
    if target_month not in options:
        raise _validation("Bulan berlaku tidak tersedia untuk dijadwalkan.")

    pairs = await _open_pairs(db)
    provided = {(p.program_id, p.class_level_id): p.amount for p in payload.prices}
    missing: list[str] = []
    new_prices: dict[tuple[uuid.UUID, uuid.UUID], int] = {}
    for p, lv in pairs:
        key = (p.id, lv.id)
        amount = provided.get(key)
        if amount is None or amount <= 0:
            missing.append(f"{lv.name} - {p.name}")
            continue
        new_prices[key] = amount
    if missing:
        raise _validation("Isi semua harga untuk program yang dibuka.", details=missing)

    current_prices = _price_map(current)
    fees: FeesIn = payload.fees
    prices_changed = any(new_prices.get(key) != current_prices.get(key) for p, lv in pairs for key in [(p.id, lv.id)])
    fees_changed = current is None or (
        current.fee_privat_sesi != fees.privat_sesi
        or current.fee_fun_holiday != fees.fun_holiday
        or current.fee_street_rolling != fees.street_rolling
        or current.fee_denda != fees.denda
    )
    if not prices_changed and not fees_changed:
        raise _validation("Belum ada perubahan")

    changed_pairs: dict[tuple[uuid.UUID, uuid.UUID], tuple[int | None, int]] = {
        (p.id, lv.id): (current_prices.get((p.id, lv.id)), new_prices[(p.id, lv.id)])
        for p, lv in pairs
        if new_prices[(p.id, lv.id)] != current_prices.get((p.id, lv.id))
    }

    version = FinanceTariffVersion(
        id=uuid.uuid4(), effective_month=target_month,
        fee_privat_sesi=fees.privat_sesi, fee_fun_holiday=fees.fun_holiday,
        fee_street_rolling=fees.street_rolling, fee_denda=fees.denda,
        notify_parents=payload.notify_parents, created_by=actor_id,
    )
    db.add(version)
    await db.flush()
    for (program_id, class_level_id), amount in new_prices.items():
        db.add(FinanceTariffPrice(
            version_id=version.id, program_id=program_id, class_level_id=class_level_id, amount=amount,
        ))

    notified_count = 0
    if payload.notify_parents:
        notified_count = await _notify_affected_families(db, changed_pairs, target_month)
    version.notified_count = notified_count

    # The at-most-one-scheduled-version rule (contract §Domain) is enforced
    # by the _conflict check above under the pg_advisory_xact_lock taken at
    # the top of this function — the lock (not a plain SELECT check alone)
    # is what makes two requests racing past that check still end with
    # exactly one 201 (contract §Tests).
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await db.refresh(version)
    return version


def _not_found() -> AppException:
    return AppException("TARIFF_NOT_FOUND", "Tarif tidak ditemukan.", 404)


async def cancel_tariff(db: AsyncSession, version_id: uuid.UUID) -> FinanceTariffVersion:
    version = (
        await db.execute(
            select(FinanceTariffVersion).where(FinanceTariffVersion.id == version_id).with_for_update()
        )
    ).scalar_one_or_none()
    if version is None:
        raise _not_found()

    today_month = month_start(club_today())
    if version.cancelled_at is not None or version.effective_month <= today_month:
        raise AppException(
            "TARIFF_NOT_CANCELLABLE", "Hanya tarif yang masih terjadwal yang bisa dibatalkan.", 409,
        )

    version.cancelled_at = datetime.now(UTC).replace(tzinfo=None)
    await db.commit()
    await db.refresh(version)
    return version
