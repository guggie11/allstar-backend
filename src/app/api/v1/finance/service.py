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

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.family import service as family_service
from app.api.v1.registration.service import club_today
from app.core.exceptions import AppException
from app.models.finance import (
    INVOICE_STATUSES,
    FinanceInvoice,
    FinanceTariffPrice,
    FinanceTariffVersion,
)
from app.models.notification import Notification
from app.models.registration import MEMBER_STATUSES, Athlete, RegistrantProfile
from app.models.training import ClassLevel, Program
from app.models.user import User
from app.schemas.finance import (
    ArrearsRowOut,
    FeesIn,
    FeesOut,
    InvoiceDetailOut,
    InvoiceHistoryItemOut,
    InvoiceLevelRef,
    InvoiceListOut,
    InvoiceProgramRef,
    InvoiceRowOut,
    InvoiceSummaryOut,
    IssueInvoicesOut,
    KpiOut,
    MonthlyRateOut,
    OtherParentOut,
    PairOut,
    StatusCountsOut,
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
    """One notification per family ACCOUNT whose active athlete's pair price
    changed (contract §Domain), reaching both "ayah dan ibu" — the design's
    bills/pengingat/kuitansi go to every linked parent account, not only the
    family owner that registered the child. Each account in a family gets
    the same lines (the child + old -> new + effective month). Returns the
    number of distinct ACCOUNTS notified (not families).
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

    by_root: dict[uuid.UUID, list[str]] = {}
    for a in rows:
        key = (a.program_id, a.level_id)
        if key not in changed:
            continue
        old_price, new_price = changed[key]
        old_text = f"Rp {old_price:,}".replace(",", ".") if old_price is not None else "belum ada"
        new_text = f"Rp {new_price:,}".replace(",", ".")
        by_root.setdefault(a.account_id, []).append(f"{a.name}: {old_text} -> {new_text}")

    if not by_root:
        return 0

    # Batched (owner fix: "no per-athlete N+1 for many athletes") — one
    # query for every affected family's root, not one per family in a loop.
    member_map = await family_service.family_member_ids_map(db, list(by_root.keys()))

    month_text = _month_label(effective_month)
    notified = 0
    for root, lines in by_root.items():
        message = f"Mulai {month_text}: " + "; ".join(lines)
        for account_id in member_map.get(root, {root}):
            db.add(Notification(
                id=uuid.uuid4(), user_id=account_id, title="Tarif iuran berubah",
                message=message, type="info", link=None,
            ))
            notified += 1
    return notified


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


# ═══════════════════════════════════════════════════════════════════════════
# Keuangan Tahap 2 — Kelola iuran (kontrak kelola-iuran.md)
# ═══════════════════════════════════════════════════════════════════════════

#: Owner decision (25 Des 2026, "ikut saran"): billing via the app starts
#: with February 2027 — no invoices for any earlier month, ever.
BILLING_START = date(2027, 2, 1)
#: Jatuh tempo is always the 10th of the billed month.
DUE_DAY = 10

_MONTHS_SHORT = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")


def _month_short_label(d: date) -> str:
    return f"{_MONTHS_SHORT[d.month - 1]} {d.year}"


def _fmt_day_month(d: date) -> str:
    return f"{d.day} {_MONTHS_SHORT[d.month - 1]}"


def _due_date(month: date) -> date:
    return date(month.year, month.month, DUE_DAY)


def activation_date(athlete: Athlete) -> date:
    """The date an athlete became a MEMBER (contract §Issuing: "use the
    member's activation/since date — read the model; document the
    field"). Same field the Anggota list's `since` uses (members/service.py
    `_list_item`): `decided_at` (set the moment a Tahap B "terima" decision
    is saved) if present, else `created_at` (an athlete created directly,
    e.g. by a test or a data migration, with no decision recorded).
    """
    dt = athlete.decided_at or athlete.created_at
    return dt.date() if isinstance(dt, datetime) else dt


def billing_start_month(activation: date) -> date:
    """Owner decision: a member who became active day 1-15 of month M is
    billed in full for M; after the 15th, billing starts at M+1."""
    first = month_start(activation)
    return first if activation.day <= 15 else _add_months(first, 1)


def issuable_months(today: date | None = None) -> list[date]:
    """Which months are issuable today (contract §Issuing): the current
    month always (it catches members who joined 1-15 of it), and next
    month once the 25th has been reached. Never before BILLING_START."""
    today = today or club_today()
    cur = month_start(today)
    out: list[date] = []
    if cur >= BILLING_START:
        out.append(cur)
    nxt = _add_months(cur, 1)
    if today.day >= 25 and nxt >= BILLING_START and nxt not in out:
        out.append(nxt)
    return out


def _insert_ignore(db: AsyncSession):
    """ON CONFLICT DO NOTHING insert builder for the current dialect
    (contract §Issuing: "PG concurrency: two issue runs at once -> no
    duplicates — unique constraint + ON CONFLICT DO NOTHING"). SQLite
    (tests) supports the same clause since 3.24, which aiosqlite ships."""
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        return pg_insert
    return sqlite_insert


def _invoice_validation(message: str) -> AppException:
    return AppException("VALIDATION_ERROR", message, 422)


def _invoice_not_found() -> AppException:
    return AppException("INVOICE_NOT_FOUND", "Tagihan tidak ditemukan.", 404)


async def issue_invoices(db: AsyncSession, month: date) -> IssueInvoicesOut:
    """Idempotent: creates only invoices that do not exist yet, for active
    athletes with a program+level set whose program is billed_monthly and
    who were already eligible (billing_start_month) by `month`. Never
    touches an existing invoice (contract §Issuing).
    """
    target_month = month_start(month)
    if target_month < BILLING_START:
        raise _invoice_validation(
            f"Belum bisa menerbitkan tagihan sebelum {_month_label(BILLING_START)}."
        )

    athletes = (
        await db.execute(select(Athlete).where(Athlete.status.in_(MEMBER_STATUSES)))
    ).scalars().all()

    created = existing = skipped_no_price = skipped_inactive = 0
    insert_fn = _insert_ignore(db)
    due = _due_date(target_month)
    for a in athletes:
        if a.status != "active":
            skipped_inactive += 1
            continue
        if a.level_id is None:
            skipped_no_price += 1
            continue
        if billing_start_month(activation_date(a)) > target_month:
            # Joined too late in (or after) this very month — not an error,
            # just not billed yet; not counted in any bucket (contract only
            # defines skipped_no_price/skipped_inactive).
            continue
        price = await price_for(db, a.program_id, a.level_id, target_month)
        if price is None:
            skipped_no_price += 1
            continue
        stmt = (
            insert_fn(FinanceInvoice)
            .values(
                id=uuid.uuid4(), athlete_id=a.id, period_month=target_month,
                program_id=a.program_id, class_level_id=a.level_id, amount=price,
                due_date=due, status="belum",
            )
            .on_conflict_do_nothing(index_elements=["athlete_id", "period_month"])
            .returning(FinanceInvoice.id)
        )
        result = await db.execute(stmt)
        if result.first() is not None:
            created += 1
        else:
            existing += 1

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return IssueInvoicesOut(
        created=created, existing=existing,
        skipped_no_price=skipped_no_price, skipped_inactive=skipped_inactive,
    )


def _initials(name: str) -> str:
    return "".join(w[0] for w in name.split() if w).upper()


def _invoice_note(inv: FinanceInvoice, today: date) -> str:
    if inv.pending_submission_id is not None:
        return "Menunggu verifikasi"
    if inv.status == "lunas":
        base = f"Lunas {_fmt_day_month(inv.paid_at)}" if inv.paid_at else "Lunas"
        return f"{base} · {inv.paid_note}" if inv.paid_note else base
    if inv.status == "dispensasi":
        return f"Dibebaskan · {inv.waived_reason}" if inv.waived_reason else "Dibebaskan"
    # belum
    if today > inv.due_date:
        return "Lewat jatuh tempo"
    if inv.last_reminded_at is not None:
        return f"Diingatkan {_fmt_day_month(inv.last_reminded_at)}"
    return f"Jatuh tempo {_fmt_day_month(inv.due_date)}"


async def _months_with_invoices(db: AsyncSession) -> list[date]:
    rows = (
        await db.execute(select(FinanceInvoice.period_month).distinct().order_by(FinanceInvoice.period_month))
    ).scalars().all()
    return list(rows)


async def _status_counts_out(db: AsyncSession, target_month: date) -> StatusCountsOut:
    rows = (
        await db.execute(
            select(FinanceInvoice.status, func.count())
            .where(FinanceInvoice.period_month == target_month)
            .group_by(FinanceInvoice.status)
        )
    ).all()
    counts = dict(rows)
    belum, lunas, disp = counts.get("belum", 0), counts.get("lunas", 0), counts.get("dispensasi", 0)
    return StatusCountsOut(all=belum + lunas + disp, belum=belum, lunas=lunas, dispensasi=disp)


async def _arrears(db: AsyncSession, target_month: date) -> list[ArrearsRowOut]:
    """Athletes with an earlier (period_month < target) invoice still
    `belum` (contract §API: "sorted months desc then amount desc")."""
    rows = (
        await db.execute(
            select(FinanceInvoice)
            .where(FinanceInvoice.period_month < target_month, FinanceInvoice.status == "belum")
            .options(selectinload(FinanceInvoice.athlete), selectinload(FinanceInvoice.class_level))
        )
    ).scalars().all()
    by_athlete: dict[uuid.UUID, list[FinanceInvoice]] = {}
    for inv in rows:
        by_athlete.setdefault(inv.athlete_id, []).append(inv)

    out: list[ArrearsRowOut] = []
    for athlete_id, invs in by_athlete.items():
        invs.sort(key=lambda i: i.period_month, reverse=True)
        level_name = invs[0].class_level.name if invs[0].class_level else None
        out.append(ArrearsRowOut(
            athlete_id=athlete_id, name=invs[0].athlete.name, level=level_name,
            months=[_month_short_label(i.period_month) for i in invs],
            amount=sum(i.amount for i in invs),
        ))
    out.sort(key=lambda r: (-len(r.months), -r.amount))
    return out


async def _monthly_rates(db: AsyncSession, target_month: date) -> list[MonthlyRateOut]:
    """Tingkat pelunasan per bulan (contract §API): last 3-6 months that
    have invoices, lunas%/belum% excluding dispensasi from the base."""
    months = [m for m in await _months_with_invoices(db) if m <= target_month][-6:]
    out: list[MonthlyRateOut] = []
    for m in months:
        rows = dict((
            await db.execute(
                select(FinanceInvoice.status, func.count())
                .where(FinanceInvoice.period_month == m)
                .group_by(FinanceInvoice.status)
            )
        ).all())
        base = sum(n for s, n in rows.items() if s != "dispensasi")
        lunas_pct = round(rows.get("lunas", 0) / base * 100) if base else 0
        belum_pct = round(rows.get("belum", 0) / base * 100) if base else 0
        out.append(MonthlyRateOut(month=m, label=_month_label(m), lunas_pct=lunas_pct, belum_pct=belum_pct))
    return out


async def _invoice_summary(db: AsyncSession, target_month: date, today: date) -> InvoiceSummaryOut:
    invoices = (
        await db.execute(select(FinanceInvoice).where(FinanceInvoice.period_month == target_month))
    ).scalars().all()
    due = _due_date(target_month)
    target = sum(i.amount for i in invoices if i.status != "dispensasi")
    collected = sum(i.amount for i in invoices if i.status == "lunas")
    unpaid = [i for i in invoices if i.status == "belum"]
    return InvoiceSummaryOut(
        target=target, collected=collected,
        pct=round(collected / target * 100) if target else 0,
        paid_count=sum(1 for i in invoices if i.status == "lunas"),
        unpaid_count=len(unpaid), unpaid_amount=sum(i.amount for i in unpaid),
        dispensasi_count=sum(1 for i in invoices if i.status == "dispensasi"),
        total_count=len(invoices), overdue=today > due, due_date=due,
        arrears=await _arrears(db, target_month), monthly_rates=await _monthly_rates(db, target_month),
        pending_count=sum(1 for i in invoices if i.pending_submission_id is not None),
    )


async def list_invoices(
    db: AsyncSession, *, month: date, status: str | None, level_id: uuid.UUID | None, q: str | None,
) -> InvoiceListOut:
    today = club_today()
    target_month = month_start(month)
    if status is not None and status not in INVOICE_STATUSES:
        raise _invoice_validation("Status tidak dikenal.")

    stmt = (
        select(FinanceInvoice)
        .where(FinanceInvoice.period_month == target_month)
        .options(
            selectinload(FinanceInvoice.athlete), selectinload(FinanceInvoice.program),
            selectinload(FinanceInvoice.class_level),
        )
    )
    if status is not None:
        stmt = stmt.where(FinanceInvoice.status == status)
    if level_id is not None:
        stmt = stmt.where(FinanceInvoice.class_level_id == level_id)
    invoices = (await db.execute(stmt)).scalars().all()

    if q:
        needle = q.strip().lower()
        invoices = [
            inv for inv in invoices
            if needle in inv.athlete.name.lower() or needle in (inv.athlete.reg_no or "").lower()
        ]

    rows = sorted(
        (
            InvoiceRowOut(
                id=inv.id, athlete_id=inv.athlete_id, reg_no=inv.athlete.reg_no, name=inv.athlete.name,
                initials=_initials(inv.athlete.name),
                level=InvoiceLevelRef(id=inv.class_level.id, name=inv.class_level.name) if inv.class_level else None,
                program=InvoiceProgramRef(id=inv.program.id, name=inv.program.name) if inv.program else None,
                amount=inv.amount, status=inv.status,
                overdue=inv.status == "belum" and today > inv.due_date,
                note=_invoice_note(inv, today), last_reminded_at=inv.last_reminded_at,
                pending_submission_id=inv.pending_submission_id,
            )
            for inv in invoices
        ),
        key=lambda r: r.name,
    )

    return InvoiceListOut(
        month=target_month, rows=rows, summary=await _invoice_summary(db, target_month, today),
        months_available=await _months_with_invoices(db), issuable_months=issuable_months(today),
        status_counts=await _status_counts_out(db, target_month),
    )


async def get_invoice_detail(db: AsyncSession, athlete_id: uuid.UUID) -> InvoiceDetailOut:
    athlete = await db.get(Athlete, athlete_id)
    if athlete is None:
        raise _invoice_not_found()

    parent_name = phone = None
    other_parents: list[OtherParentOut] = []
    if not athlete.is_self:
        account = await db.get(User, athlete.account_id)
        profile = await db.get(RegistrantProfile, athlete.account_id)
        parent_name = account.name if account else None
        phone = profile.phone if profile else None

        # Owner fix: design sends bills/pengingat/kuitansi to "ayah dan
        # ibu" — surface the second linked parent too (owner stays primary).
        family_ids = await family_service.family_member_ids(db, athlete.account_id)
        for other_id in sorted(family_ids - {athlete.account_id}, key=str):
            other_user = await db.get(User, other_id)
            if other_user is None:
                continue
            other_profile = await db.get(RegistrantProfile, other_id)
            other_parents.append(
                OtherParentOut(name=other_user.name, phone=other_profile.phone if other_profile else None)
            )

    history_rows = (
        await db.execute(
            select(FinanceInvoice).where(FinanceInvoice.athlete_id == athlete_id)
            .order_by(FinanceInvoice.period_month.desc()).limit(6)
        )
    ).scalars().all()
    history = [
        InvoiceHistoryItemOut(
            id=i.id, period_month=i.period_month, label=_month_label(i.period_month), status=i.status,
            amount=i.amount, paid_at=i.paid_at, paid_note=i.paid_note, waived_reason=i.waived_reason,
        )
        for i in history_rows
    ]
    latest = history_rows[0] if history_rows else None
    return InvoiceDetailOut(
        athlete_id=athlete.id, name=athlete.name, parent_name=parent_name, phone=phone,
        other_parents=other_parents,
        amount=latest.amount if latest else 0, period_month=latest.period_month if latest else None,
        history=history,
    )


async def _lock_invoice(db: AsyncSession, invoice_id: uuid.UUID) -> FinanceInvoice:
    invoice = (
        await db.execute(select(FinanceInvoice).where(FinanceInvoice.id == invoice_id).with_for_update())
    ).scalar_one_or_none()
    if invoice is None:
        raise _invoice_not_found()
    return invoice


async def update_invoice_status(
    db: AsyncSession, invoice_id: uuid.UUID, payload, actor_id: uuid.UUID | None,
) -> FinanceInvoice:
    invoice = await _lock_invoice(db, invoice_id)
    if invoice.pending_submission_id is not None:
        # Keuangan Tahap 3 (kontrak pembayaran.md §Domain): a submission is
        # `menunggu` review on this exact invoice — review that proof first
        # instead of letting a manual status change race ahead of it.
        raise AppException(
            "PAYMENT_PENDING_REVIEW",
            "Ada bukti transfer menunggu verifikasi untuk tagihan ini. Tinjau buktinya dulu.",
            409,
        )
    today = club_today()
    if payload.status == "dispensasi":
        if not (payload.waived_reason and payload.waived_reason.strip()):
            raise _invoice_validation("Alasan dispensasi wajib diisi.")
        invoice.status, invoice.waived_reason = "dispensasi", payload.waived_reason
        invoice.paid_at, invoice.paid_note = None, None
    elif payload.status == "lunas":
        invoice.status = "lunas"
        invoice.paid_at = payload.paid_at or today
        invoice.paid_note = payload.paid_note
        invoice.waived_reason = None
    else:  # belum
        invoice.status = "belum"
        invoice.paid_at, invoice.paid_note, invoice.waived_reason = None, None, None
    invoice.updated_by = actor_id
    await db.commit()
    await db.refresh(invoice)
    return invoice


async def bulk_mark_lunas(db: AsyncSession, ids: list[uuid.UUID], actor_id: uuid.UUID | None) -> dict:
    today = club_today()
    updated = 0
    skipped: list[dict] = []
    # Sorted so two overlapping bulk calls lock rows in the same order
    # (same reasoning as members.bulk_move) instead of deadlocking.
    for invoice_id in sorted(dict.fromkeys(ids)):
        invoice = (
            await db.execute(select(FinanceInvoice).where(FinanceInvoice.id == invoice_id).with_for_update())
        ).scalar_one_or_none()
        if invoice is None:
            skipped.append({"id": invoice_id, "code": "NOT_FOUND", "message": "Tagihan tidak ditemukan"})
            continue
        if invoice.status == "lunas":
            skipped.append({"id": invoice_id, "code": "ALREADY_LUNAS", "message": "Sudah lunas"})
            continue
        if invoice.pending_submission_id is not None:
            skipped.append({
                "id": invoice_id, "code": "PAYMENT_PENDING_REVIEW",
                "message": "Ada bukti transfer menunggu verifikasi",
            })
            continue
        invoice.status = "lunas"
        invoice.paid_at = today
        invoice.paid_note = None
        invoice.waived_reason = None
        invoice.updated_by = actor_id
        updated += 1
    await db.commit()
    return {"updated": updated, "skipped": skipped}


async def remind_invoices(db: AsyncSession, ids: list[uuid.UUID]) -> dict:
    """In-app notification to every account in the athlete's family — owner
    fix: design sends bills/pengingat/kuitansi to "ayah dan ibu", not only
    `Athlete.account_id` (the family owner who registered the child). Only
    `belum`, at most once per invoice per day; `sent` still counts invoices
    reminded, not individual notifications fired.
    """
    today = club_today()
    skipped = 0
    due_invoices: list[FinanceInvoice] = []
    for invoice_id in sorted(dict.fromkeys(ids)):
        invoice = (
            await db.execute(
                select(FinanceInvoice).where(FinanceInvoice.id == invoice_id)
                .options(selectinload(FinanceInvoice.athlete))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if invoice is None or invoice.status != "belum" or invoice.last_reminded_at == today:
            skipped += 1
            continue
        due_invoices.append(invoice)

    sent = 0
    if due_invoices:
        # Batched (owner fix: "no per-athlete N+1 for many athletes") — one
        # query for every invoice's family root at once.
        roots = [inv.athlete.account_id for inv in due_invoices]
        member_map = await family_service.family_member_ids_map(db, roots)
        for invoice in due_invoices:
            athlete = invoice.athlete
            amount_text = f"Rp {invoice.amount:,}".replace(",", ".")
            message = (
                f"Iuran {_month_label(invoice.period_month)} {athlete.name} {amount_text} belum dibayar. "
                f"Jatuh tempo {_fmt_day_month(invoice.due_date)}."
            )
            for account_id in member_map.get(athlete.account_id, {athlete.account_id}):
                db.add(Notification(
                    id=uuid.uuid4(), user_id=account_id, title="Pengingat iuran",
                    message=message, type="warning", link=None,
                ))
            invoice.last_reminded_at = today
            sent += 1
    await db.commit()
    return {"sent": sent, "skipped": skipped}


async def invoice_status_map(
    db: AsyncSession, athlete_ids: list[uuid.UUID], month: date,
) -> dict[uuid.UUID, str]:
    """Current-month `invoice_status` per athlete (contract §API, Anggota
    `invoice_status`): one batched query, same pattern as
    members.attendance_pct_map. Only meaningful for ACTIVE members — the
    caller (members/service.py) overrides cuti/nonaktif to "dibekukan" and
    missing entries to "none" (no invoice at all).
    """
    if not athlete_ids:
        return {}
    today = club_today()
    rows = (
        await db.execute(
            select(FinanceInvoice).where(
                FinanceInvoice.athlete_id.in_(athlete_ids), FinanceInvoice.period_month == month_start(month),
            )
        )
    ).scalars().all()
    out: dict[uuid.UUID, str] = {}
    for inv in rows:
        if inv.pending_submission_id is not None:
            out[inv.athlete_id] = "menunggu"
        elif inv.status == "lunas":
            out[inv.athlete_id] = "lunas"
        elif inv.status == "dispensasi":
            out[inv.athlete_id] = "dispensasi"
        else:
            out[inv.athlete_id] = "terlambat" if today > inv.due_date else "belum"
    return out
