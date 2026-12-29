"""Honor Tahap 2 (kontrak honor-tahap2.md): payroll periods — auto calc per
hour, manual lines, submit/approve/return, snapshot, slip PDF.

Owner decisions (29 Des 2026, contract):
  1. Session pay per hour: hourly = resolved s2 / 2, else resolved s3 / 3.
     Program billed_monthly=True -> per-hour; kind='regular' and
     billed_monthly=False (Latihan bersama) -> lb flat/session; anything
     else (event/seasonal) -> ev per distinct date.
  2. Sessions counted: training_session_coaches rows for the coach, date
     within the period AND <= club_today(), status != 'diliburkan'.
     masuk_at IS NULL still counts but is flagged no_checkin.
  3. Automatic: gp/tj (monthly x cycle factor), per-hour sessions, lb, ev,
     tr. Everything else is a manual line.
"""
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.payroll import service as contract_service
from app.api.v1.payroll.service import (
    _component_catalog,
    _scheme_of,
    _versions_of,
    club_today,
    get_settings,
    has_permission,
    is_self,
    next_period_start,
    payday_for,
    period_for,
)
from app.api.v1.registration.service import CLUB_TZ
from app.core.exceptions import AppException
from app.core.notifications import create_notification
from app.core.pdf import _date_id
from app.models.coach import CoachProfile
from app.models.payroll import (
    PayrollContract,
    PayrollManualLine,
    PayrollRun,
    PayrollSettings,
    PayrollSlip,
    PayrollSlipLine,
)
from app.models.session import TrainingSession, TrainingSessionCoach
from app.models.staff import StaffMember

#: Cycle -> factor applied to monthly rupiah amounts (gp/tj), per the
#: contract's Owner decision 3 ("bulanan 1, duamingguan 0.5, mingguan 0.25").
_CYCLE_FACTOR = {"bulanan": 1.0, "duamingguan": 0.5, "mingguan": 0.25}

#: Komponen codes selectable for a manual 'komponen' line (Owner decision
#: 3's explicit list, plus tr/ev which decision 2 says are manual
#: quantities for staff since they have no sessions to derive them from).
KOMPONEN_CODES = {"pv", "as", "emas", "perak", "perunggu", "pa", "tr", "ev"}

_POSITION_LABEL = {"head_coach": "Head Coach", "coach": "Coach", "assistant": "Asisten"}
_JOB_LABEL = {
    "admin_ops": "Admin operasional", "social_media": "Sosial media",
    "cleaning": "Kebersihan", "other": "Pegawai lain",
}


def _error(code: str, message: str, status: int, details: list[str] | None = None) -> AppException:
    return AppException(code=code, message=message, status_code=status, details=details)


def _validation(message: str, details: list[str] | None = None) -> AppException:
    return _error("VALIDATION_ERROR", message, 422, details)


def _rupiah(amount: int) -> str:
    sign = "− " if amount < 0 else ""
    return f"{sign}Rp {abs(amount):,}".replace(",", ".")


def _round_rp(x: float) -> int:
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


def _hours_text(hours: float) -> str:
    return str(int(hours)) if hours == int(hours) else f"{hours:.1f}".replace(".", ",")


# ═══════════════════════════════════════════════════════════════════════════
# Settings-version lookup for an arbitrary date (not just "today")
# ═══════════════════════════════════════════════════════════════════════════


async def _settings_version_at(db: AsyncSession, target: date) -> PayrollSettings:
    await contract_service._ensure_default_settings(db)
    versions = await contract_service._all_settings(db)
    past = [v for v in versions if v.effective_from <= target]
    if not past:
        raise _error("PAYROLL_PERIOD_NOT_FOUND", "Periode tidak ditemukan.", 404)
    return max(past, key=lambda v: v.effective_from)


# ═══════════════════════════════════════════════════════════════════════════
# Run lookup / lazy creation
# ═══════════════════════════════════════════════════════════════════════════


async def _run_by_start(db: AsyncSession, period_start: date) -> PayrollRun | None:
    return (
        await db.execute(select(PayrollRun).where(PayrollRun.period_start == period_start))
    ).scalar_one_or_none()


async def get_or_create_run(db: AsyncSession, period_start: date) -> PayrollRun:
    """Create the run lazily the first time this period is viewed/edited
    (contract §Flow). `period_start` must be a real period boundary for the
    settings version active then — otherwise 404.
    """
    existing = await _run_by_start(db, period_start)
    if existing is not None:
        return existing

    version = await _settings_version_at(db, period_start)
    start, end = period_for(version.cycle, version.cutoff, version.effective_from, period_start)
    if start != period_start:
        raise _error("PAYROLL_PERIOD_NOT_FOUND", "Periode tidak ditemukan.", 404)
    payday = payday_for(version.cycle, version.payday, end)

    run = PayrollRun(
        id=uuid.uuid4(), period_start=start, period_end=end, payday=payday,
        cycle=version.cycle, cutoff=version.cutoff, status="draf",
    )
    db.add(run)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        existing = await _run_by_start(db, period_start)
        if existing is not None:
            return existing
        raise
    await db.refresh(run)
    return run


async def current_period_start(db: AsyncSession) -> date:
    settings = await get_settings(db)
    return settings.current_period.start


# ═══════════════════════════════════════════════════════════════════════════
# People list (coaches + staff, both groups)
# ═══════════════════════════════════════════════════════════════════════════


@dataclass
class _Person:
    person_type: str
    id: uuid.UUID
    name: str
    role: str


async def _all_people(db: AsyncSession) -> list[_Person]:
    coaches = (await db.execute(select(CoachProfile))).scalars().all()
    staff = (await db.execute(select(StaffMember))).scalars().all()
    out = [
        _Person("coach", c.id, c.user.name, _POSITION_LABEL.get(c.position, c.position))
        for c in coaches
    ]
    out += [
        _Person("staff", s.id, s.name, _JOB_LABEL.get(s.job, s.job))
        for s in staff
    ]
    return out


async def _get_person_row(db: AsyncSession, person_type: str, person_id: uuid.UUID):
    if person_type == "coach":
        row = await db.get(CoachProfile, person_id)
        if row is None:
            raise _error("PAYROLL_PERSON_NOT_FOUND", "Coach tidak ditemukan.", 404)
        return _Person("coach", row.id, row.user.name, _POSITION_LABEL.get(row.position, row.position)), row
    if person_type == "staff":
        row = await db.get(StaffMember, person_id)
        if row is None:
            raise _error("PAYROLL_PERSON_NOT_FOUND", "Pegawai tidak ditemukan.", 404)
        return _Person("staff", row.id, row.name, _JOB_LABEL.get(row.job, row.job)), row
    raise _validation("Jenis orang tidak dikenal.")


async def _contract_at(
    db: AsyncSession, person_type: str, person_id: uuid.UUID, period_start: date,
) -> PayrollContract | None:
    versions = await _versions_of(db, person_type, person_id)
    past = [v for v in versions if v.effective_from <= period_start]
    return max(past, key=lambda v: v.effective_from) if past else None


def _resolved_amount(contract: PayrollContract | None, catalog: dict, code: str) -> int | None:
    if contract is None:
        return None
    comp = next((c for c in contract.components if c.code == code), None)
    if comp is None:
        return None
    if comp.amount is not None:
        return comp.amount
    cat = catalog.get(code)
    return cat.default_rate if cat else None


# ═══════════════════════════════════════════════════════════════════════════
# Session-derived automatic lines (coaches only)
# ═══════════════════════════════════════════════════════════════════════════


@dataclass
class _Line:
    type: str
    code: str | None
    name: str
    qty: int | None
    rate: int | None
    amount: int
    calc: str
    no_checkin: bool = False


@dataclass
class _Calc:
    lines: list[_Line] = field(default_factory=list)
    sessions: list[dict] = field(default_factory=list)
    no_checkin_count: int = 0

    @property
    def total(self) -> int:
        return sum(ln.amount for ln in self.lines)


async def _coach_sessions(
    db: AsyncSession, coach_id: uuid.UUID, period_start: date, period_end: date,
) -> list[tuple[TrainingSessionCoach, TrainingSession]]:
    today = club_today()
    end_cap = min(period_end, today)
    if period_start > end_cap:
        return []
    rows = (
        await db.execute(
            select(TrainingSessionCoach)
            .join(TrainingSession, TrainingSession.id == TrainingSessionCoach.session_id)
            .where(
                TrainingSessionCoach.coach_profile_id == coach_id,
                TrainingSession.date >= period_start,
                TrainingSession.date <= end_cap,
                TrainingSession.status != "diliburkan",
            )
            .options(selectinload(TrainingSessionCoach.session))
        )
    ).scalars().all()
    return [(r, r.session) for r in rows]


def _duration_hours(session: TrainingSession) -> float:
    start = datetime.combine(date.min, session.start_time)
    end = datetime.combine(date.min, session.end_time)
    return (end - start).total_seconds() / 3600


async def _compute_coach_auto(
    db: AsyncSession, coach: CoachProfile, contract: PayrollContract | None,
    catalog: dict, period_start: date, period_end: date, factor: float,
) -> _Calc:
    calc = _Calc()
    if contract is None:
        return calc

    gp = _resolved_amount(contract, catalog, "gp")
    if gp is not None:
        amt = _round_rp(gp * factor)
        calc.lines.append(_Line(
            "gp", "gp", "Gaji pokok", None, gp, amt,
            "Gaji bulanan sesuai kontrak" if factor >= 1 else f"{_rupiah(gp)} × {factor:g} periode",
        ))
    if coach.position == "head_coach":
        tj = _resolved_amount(contract, catalog, "tj")
        if tj is not None:
            amt = _round_rp(tj * factor)
            calc.lines.append(_Line(
                "tj", "tj", "Tunjangan Head Coach", None, tj, amt,
                f"{_rupiah(tj)}/bulan" + ("" if factor >= 1 else f" × {factor:g}"),
            ))

    pairs = await _coach_sessions(db, coach.id, period_start, period_end)

    hourly_code, hourly_rate = None, None
    s2 = _resolved_amount(contract, catalog, "s2")
    s3 = _resolved_amount(contract, catalog, "s3")
    if s2 is not None:
        hourly_code, hourly_rate = "s2", s2 / 2
    elif s3 is not None:
        hourly_code, hourly_rate = "s3", s3 / 3

    lb_rate = _resolved_amount(contract, catalog, "lb")
    ev_rate = _resolved_amount(contract, catalog, "ev")
    tr_rate = _resolved_amount(contract, catalog, "tr")

    per_hour_amount = 0
    per_hour_count = 0
    per_hour_hours = 0.0
    lb_count = 0
    ev_dates: set[date] = set()
    tr_count = 0

    for tsc, session in pairs:
        no_checkin = tsc.masuk_at is None
        program = session.program
        kind_label = "jam"
        has_component = False
        tr_count += 1
        if no_checkin:
            calc.no_checkin_count += 1

        if program.billed_monthly:
            if hourly_rate is not None:
                hours = _duration_hours(session)
                amt = _round_rp(hourly_rate * hours)
                per_hour_amount += amt
                per_hour_count += 1
                per_hour_hours += hours
                has_component = True
            kind_label = "per jam"
        elif program.kind == "regular":
            if lb_rate is not None:
                lb_count += 1
                has_component = True
            kind_label = "latihan bersama"
        else:
            if ev_rate is not None:
                ev_dates.add(session.date)
                has_component = True
            kind_label = "event"

        calc.sessions.append({
            "date": session.date, "program": program.name,
            "duration_minutes": int(round(_duration_hours(session) * 60)),
            "no_checkin": no_checkin, "kind": kind_label, "has_component": has_component,
        })

    if per_hour_count:
        calc.lines.append(_Line(
            "jam", hourly_code, "Honor sesi per jam", per_hour_count, _round_rp(hourly_rate),
            per_hour_amount,
            f"{per_hour_count} sesi · {_hours_text(per_hour_hours)} jam × {_rupiah(_round_rp(hourly_rate))}/jam",
        ))
    if lb_count and lb_rate is not None:
        amt = _round_rp(lb_count * lb_rate)
        calc.lines.append(_Line(
            "lb", "lb", "Latihan bersama", lb_count, lb_rate, amt,
            f"{lb_count} sesi × {_rupiah(lb_rate)}/sesi",
        ))
    if ev_dates and ev_rate is not None:
        n = len(ev_dates)
        amt = _round_rp(n * ev_rate)
        calc.lines.append(_Line(
            "ev", "ev", "Honor event", n, ev_rate, amt,
            f"{n} hari × {_rupiah(ev_rate)}/hari",
        ))
    if tr_count and tr_rate is not None:
        amt = _round_rp(tr_count * tr_rate)
        calc.lines.append(_Line(
            "tr", "tr", "Uang transport", tr_count, tr_rate, amt,
            f"{tr_count} hadir × {_rupiah(tr_rate)}/hadir",
        ))
    return calc


async def _compute_staff_auto(
    staff: StaffMember, contract: PayrollContract | None, catalog: dict, factor: float,
) -> _Calc:
    calc = _Calc()
    if contract is None:
        return calc
    gp = _resolved_amount(contract, catalog, "gp")
    if gp is not None:
        amt = _round_rp(gp * factor)
        calc.lines.append(_Line(
            "gp", "gp", "Gaji pokok", None, gp, amt,
            "Gaji bulanan sesuai kontrak" if factor >= 1 else f"{_rupiah(gp)} × {factor:g} periode",
        ))
    return calc


# ═══════════════════════════════════════════════════════════════════════════
# Manual lines (draf only)
# ═══════════════════════════════════════════════════════════════════════════


def _manual_line_filter(person_type: str, person_id: uuid.UUID):
    if person_type == "coach":
        return PayrollManualLine.coach_profile_id == person_id
    return PayrollManualLine.staff_member_id == person_id


async def _manual_lines_for(
    db: AsyncSession, run_id: uuid.UUID, person_type: str, person_id: uuid.UUID,
) -> list[PayrollManualLine]:
    return list(
        (
            await db.execute(
                select(PayrollManualLine).where(
                    PayrollManualLine.run_id == run_id, _manual_line_filter(person_type, person_id),
                ).order_by(PayrollManualLine.created_at)
            )
        ).scalars().all()
    )


def _manual_calc_text(line: PayrollManualLine, catalog: dict) -> str:
    if line.kind == "lembur":
        rate = _round_rp(line.amount / line.qty) if line.qty else 0
        return f"{line.qty} jam × {_rupiah(rate)}/jam · {line.note}"
    if line.kind in ("bonus", "kasbon", "potongan"):
        return line.note
    cat = catalog.get(line.code)
    name = cat.name if cat else line.code
    if line.code == "pv":
        base = line.base_amount or 0
        pct = round(line.amount / base * 100, 2) if base else 0
        pct_text = f"{pct:g}"
        return f"{pct_text}% × {_rupiah(base)} (dasar) · {line.note}"
    rate = _round_rp(abs(line.amount) / line.qty) if line.qty else 0
    unit = f"{_rupiah(rate)}{cat.unit or ''}" if cat else _rupiah(rate)
    return f"{line.qty} × {unit} · {name} · {line.note}"


async def add_manual_line(
    db: AsyncSession, run: PayrollRun, person_type: str, person_id: uuid.UUID,
    payload, actor_id: uuid.UUID | None,
) -> PayrollManualLine:
    if run.status != "draf":
        raise _error("PAYROLL_RUN_LOCKED", "Periode ini sudah tidak bisa diubah.", 409)
    person, row = await _get_person_row(db, person_type, person_id)
    contract = await _contract_at(db, person_type, person_id, run.period_start)
    catalog = await _component_catalog(db)

    kind = payload.kind
    if kind == "lembur":
        if not payload.qty or payload.qty <= 0:
            raise _validation("Jumlah jam lembur wajib diisi.")
        rate = _resolved_amount(contract, catalog, "lm")
        if rate is None:
            raise _validation("Tarif lembur belum diatur untuk orang ini.")
        amount = _round_rp(payload.qty * rate)
        code = "lm"
    elif kind == "bonus":
        if not payload.qty:
            raise _validation("Jumlah bonus wajib diisi.")
        amount = payload.qty
        code = None
    elif kind == "kasbon":
        if not payload.qty:
            raise _validation("Jumlah kasbon wajib diisi.")
        amount = -payload.qty
        code = None
    elif kind == "potongan":
        if not payload.qty:
            raise _validation("Jumlah potongan wajib diisi.")
        amount = -payload.qty
        code = None
    elif kind == "komponen":
        if payload.code not in KOMPONEN_CODES:
            raise _validation("Komponen tidak valid untuk baris manual.")
        cat = catalog.get(payload.code)
        if cat is None:
            raise _validation("Komponen tidak dikenal.")
        if cat.audience == "coach" and person_type != "coach":
            raise _validation(f"Komponen {cat.name!r} hanya untuk coach.")
        if payload.code == "pv":
            if not payload.base_amount or payload.base_amount <= 0:
                raise _validation("Dasar perhitungan (Rp) wajib diisi untuk bagi hasil privat.")
            rate = _resolved_amount(contract, catalog, "pv")
            if rate is None:
                raise _validation("Tarif bagi hasil privat belum diatur.")
            amount = _round_rp(payload.base_amount * rate / 100)
            # pv is a percent of base_amount — qty is not used/required and is
            # never stored (avoids it being misread as the percent, see
            # _manual_calc_text).
            payload.qty = None
        else:
            if not payload.qty or payload.qty <= 0:
                raise _validation("Jumlah wajib diisi.")
            rate = _resolved_amount(contract, catalog, payload.code)
            if rate is None:
                raise _validation(f"Tarif {cat.name!r} belum diatur untuk orang ini.")
            sign = -1 if cat.type == "POTONGAN" else 1
            amount = sign * _round_rp(payload.qty * rate)
        code = payload.code
    else:
        raise _validation("Jenis baris tidak dikenal.")

    line = PayrollManualLine(
        id=uuid.uuid4(), run_id=run.id, kind=kind, code=code,
        qty=payload.qty, base_amount=payload.base_amount, amount=amount,
        note=payload.note, created_by=actor_id,
        coach_profile_id=person_id if person_type == "coach" else None,
        staff_member_id=person_id if person_type == "staff" else None,
    )
    db.add(line)
    await db.commit()
    await db.refresh(line)
    return line


async def delete_manual_line(
    db: AsyncSession, run: PayrollRun, person_type: str, person_id: uuid.UUID, line_id: uuid.UUID,
) -> None:
    if run.status != "draf":
        raise _error("PAYROLL_RUN_LOCKED", "Periode ini sudah tidak bisa diubah.", 409)
    line = await db.get(PayrollManualLine, line_id)
    if line is None or line.run_id != run.id or line not in await _manual_lines_for(
        db, run.id, person_type, person_id,
    ):
        raise _error("PAYROLL_LINE_NOT_FOUND", "Baris tidak ditemukan.", 404)
    await db.delete(line)
    await db.commit()


# ═══════════════════════════════════════════════════════════════════════════
# Full person calc (lines + manual + sessions + bank)
# ═══════════════════════════════════════════════════════════════════════════


@dataclass
class PersonResult:
    person_type: str
    id: uuid.UUID
    name: str
    role: str
    scheme: str
    lines: list[_Line]
    manual: list[PayrollManualLine]
    total: int
    no_checkin_count: int
    sessions: list[dict]
    bank_name: str | None
    bank_account_number: str | None
    bank_account_holder: str | None


async def compute_person(
    db: AsyncSession, run: PayrollRun, person_type: str, person_id: uuid.UUID,
) -> PersonResult:
    person, row = await _get_person_row(db, person_type, person_id)
    contract = await _contract_at(db, person_type, person_id, run.period_start)
    catalog = await _component_catalog(db)
    factor = _CYCLE_FACTOR.get(run.cycle, 1.0)

    if person_type == "coach":
        auto = await _compute_coach_auto(db, row, contract, catalog, run.period_start, run.period_end, factor)
    else:
        auto = await _compute_staff_auto(row, contract, catalog, factor)

    manual = await _manual_lines_for(db, run.id, person_type, person_id)
    lines = list(auto.lines)
    total = auto.total + sum(m.amount for m in manual)

    codes = {c.code for c in contract.components} if contract else set()
    scheme = _scheme_of(codes)
    if scheme == "PER SESI" and person_type == "staff":
        scheme = "PER EVENT"
    if contract is None:
        scheme = "BELUM DIATUR"

    return PersonResult(
        person_type=person_type, id=person_id, name=person.name, role=person.role, scheme=scheme,
        lines=lines, manual=manual, total=total, no_checkin_count=auto.no_checkin_count,
        sessions=auto.sessions,
        bank_name=contract.bank_name if contract else None,
        bank_account_number=contract.bank_account_number if contract else None,
        bank_account_holder=contract.bank_account_holder if contract else None,
    )


def _component_summary(lines: list[_Line]) -> str:
    nonzero = [ln for ln in lines if ln.amount != 0]
    if not nonzero:
        return "Belum ada komponen"
    names = [ln.name for ln in nonzero[:3]]
    return f"{len(nonzero)} komponen · " + ", ".join(names)


# ═══════════════════════════════════════════════════════════════════════════
# Period assembly (draf: live; else: from frozen slips)
# ═══════════════════════════════════════════════════════════════════════════


def can_submit(run: PayrollRun) -> tuple[bool, str | None]:
    if run.status != "draf":
        return False, None
    today = club_today()
    if today <= run.period_end:
        return False, f"Periode belum selesai (tutup hitung {_date_id(run.period_end)})"
    return True, None


async def _period_people_live(db: AsyncSession, run: PayrollRun) -> list[dict]:
    people = await _all_people(db)
    out = []
    for p in people:
        result = await compute_person(db, run, p.person_type, p.id)
        out.append({
            "person_type": result.person_type, "id": result.id, "name": result.name,
            "role": result.role, "scheme": result.scheme,
            "component_summary": _component_summary(result.lines + [
                _Line(m.kind, m.code, m.note, m.qty, None, m.amount, "") for m in result.manual
            ]),
            "total": result.total, "status": run.status if result.scheme != "BELUM DIATUR" else "BELUM DIATUR",
            "no_checkin_count": result.no_checkin_count,
        })
    out.sort(key=lambda r: r["name"])
    return out


async def _period_people_frozen(db: AsyncSession, run: PayrollRun) -> list[dict]:
    out = []
    for slip in run.slips:
        person_type = "coach" if slip.coach_profile_id else "staff"
        person_id = slip.coach_profile_id or slip.staff_member_id
        out.append({
            "person_type": person_type, "id": person_id, "name": slip.name, "role": slip.role,
            "scheme": slip.scheme,
            "component_summary": _component_summary([
                _Line(ln.type, ln.code, ln.name, ln.qty, ln.rate, ln.amount, ln.calc_text) for ln in slip.lines
            ]),
            "total": slip.total, "status": run.status, "no_checkin_count": slip.no_checkin_count,
        })
    out.sort(key=lambda r: r["name"])
    return out


async def get_period(db: AsyncSession, period_start: date) -> dict:
    run = await get_or_create_run(db, period_start)
    if run.status == "draf":
        people = await _period_people_live(db, run)
    else:
        people = await _period_people_frozen(db, run)

    honor_coach = sum(p["total"] for p in people if p["person_type"] == "coach")
    gaji_pegawai = sum(p["total"] for p in people if p["person_type"] == "staff")
    total = honor_coach + gaji_pegawai

    # Bonus/potongan KPI: sum over actual lines (live) or frozen slip lines.
    bonus = 0
    potongan = 0
    if run.status == "draf":
        for p in await _all_people(db):
            result = await compute_person(db, run, p.person_type, p.id)
            for ln in result.lines:
                if ln.type in ("emas", "perak", "perunggu") or ln.amount > 0 and ln.type == "bonus":
                    bonus += ln.amount
                if ln.amount < 0:
                    potongan += ln.amount
            for m in result.manual:
                if m.kind == "bonus" or m.code in ("emas", "perak", "perunggu"):
                    bonus += m.amount
                if m.amount < 0:
                    potongan += m.amount
    else:
        for slip in run.slips:
            for ln in slip.lines:
                if ln.type == "bonus" or ln.code in ("emas", "perak", "perunggu"):
                    bonus += ln.amount
                if ln.amount < 0:
                    potongan += ln.amount

    ok, reason = can_submit(run)
    return {
        "period": {"start": run.period_start, "end": run.period_end, "payday": run.payday},
        "status": run.status,
        "kpis": {
            "total": total, "honor_coach": honor_coach, "gaji_pegawai": gaji_pegawai,
            "bonus": bonus, "potongan": potongan,
        },
        "people": people,
        "can_submit": ok,
        "submit_reason": reason,
        "returned_note": run.returned_note,
    }


async def get_person_detail(
    db: AsyncSession, period_start: date, person_type: str, person_id: uuid.UUID, *, show_bank: bool,
) -> dict:
    run = await get_or_create_run(db, period_start)
    if run.status == "draf":
        result = await compute_person(db, run, person_type, person_id)
        lines = [SlipLine_like(ln) for ln in result.lines]
        manual_out = []
        catalog = await _component_catalog(db)
        for m in result.manual:
            manual_out.append({
                "id": m.id, "kind": m.kind, "code": m.code, "qty": m.qty,
                "base_amount": m.base_amount, "amount": m.amount, "note": m.note,
                "calc": _manual_calc_text(m, catalog), "created_at": m.created_at,
            })
        bank_number = result.bank_account_number if show_bank else contract_service._mask(result.bank_account_number)
        return {
            "person_type": person_type, "id": person_id, "name": result.name, "role": result.role,
            "scheme": result.scheme, "status": run.status,
            "lines": [ln.__dict__ for ln in lines],
            "manual_lines": manual_out,
            "total": result.total, "no_checkin_count": result.no_checkin_count,
            "sessions": result.sessions,
            "bank_name": result.bank_name, "bank_account_number": bank_number,
            "bank_account_holder": result.bank_account_holder,
            "locked": False,
        }

    slip = next(
        (s for s in run.slips if (s.coach_profile_id or s.staff_member_id) == person_id), None,
    )
    if slip is None:
        raise _error("PAYROLL_PERSON_NOT_FOUND", "Slip tidak ditemukan untuk periode ini.", 404)
    bank_number = slip.bank_account_number if show_bank else contract_service._mask(slip.bank_account_number)
    return {
        "person_type": person_type, "id": person_id, "name": slip.name, "role": slip.role,
        "scheme": slip.scheme, "status": run.status,
        "lines": [
            {
                "type": ln.type, "code": ln.code, "name": ln.name, "qty": ln.qty, "rate": ln.rate,
                "amount": ln.amount, "calc": ln.calc_text, "no_checkin": ln.no_checkin,
            }
            for ln in slip.lines
        ],
        "manual_lines": [],
        "total": slip.total, "no_checkin_count": slip.no_checkin_count,
        "sessions": [],
        "bank_name": slip.bank_name, "bank_account_number": bank_number,
        "bank_account_holder": slip.bank_account_holder,
        "locked": True,
    }


@dataclass
class SlipLine_like:
    type: str
    code: str | None
    name: str
    qty: int | None
    rate: int | None
    amount: int
    calc: str
    no_checkin: bool = False

    def __init__(self, ln: _Line):
        self.type, self.code, self.name = ln.type, ln.code, ln.name
        self.qty, self.rate, self.amount, self.calc = ln.qty, ln.rate, ln.amount, ln.calc
        self.no_checkin = ln.no_checkin


# ═══════════════════════════════════════════════════════════════════════════
# Transitions: submit / approve / return
# ═══════════════════════════════════════════════════════════════════════════


async def _lock_run(db: AsyncSession, run_id: uuid.UUID) -> PayrollRun:
    """Postgres row lock for the transition (contract: "lock the run row
    (FOR UPDATE / advisory lock like finance) for transitions"). SQLite
    (tests) has one connection at a time so FOR UPDATE is a no-op there,
    same caveat as finance.py's pg_advisory_xact_lock.
    """
    result = await db.execute(select(PayrollRun).where(PayrollRun.id == run_id).with_for_update())
    row = result.scalar_one_or_none()
    if row is None:
        raise _error("PAYROLL_PERIOD_NOT_FOUND", "Periode tidak ditemukan.", 404)
    return row


async def submit_run(db: AsyncSession, period_start: date, actor_id: uuid.UUID | None) -> dict:
    run0 = await get_or_create_run(db, period_start)
    run = await _lock_run(db, run0.id)
    if run.status != "draf":
        raise _error("PAYROLL_RUN_LOCKED", "Periode ini sudah diajukan atau disetujui.", 409)
    ok, reason = can_submit(run)
    if not ok:
        raise _error("PAYROLL_PERIOD_NOT_CLOSED", reason or "Periode belum selesai.", 409)

    catalog = await _component_catalog(db)
    people = await _all_people(db)
    total_coach = total_staff = total_bonus = total_potongan = 0

    for p in people:
        result = await compute_person(db, run, p.person_type, p.id)
        if result.scheme == "BELUM DIATUR" and not result.manual and result.total == 0:
            continue  # nothing to pay and nothing manual recorded — no slip
        slip = PayrollSlip(
            id=uuid.uuid4(), run_id=run.id, name=result.name, role=result.role, scheme=result.scheme,
            bank_name=result.bank_name, bank_account_number=result.bank_account_number,
            bank_account_holder=result.bank_account_holder, total=result.total,
            no_checkin_count=result.no_checkin_count,
            coach_profile_id=p.id if p.person_type == "coach" else None,
            staff_member_id=p.id if p.person_type == "staff" else None,
        )
        db.add(slip)
        await db.flush()
        order = 0
        for ln in result.lines:
            db.add(PayrollSlipLine(
                id=uuid.uuid4(), slip_id=slip.id, type=ln.type, code=ln.code, name=ln.name,
                qty=ln.qty, rate=ln.rate, amount=ln.amount, calc_text=ln.calc, no_checkin=ln.no_checkin,
                order_index=order,
            ))
            order += 1
        for m in result.manual:
            db.add(PayrollSlipLine(
                id=uuid.uuid4(), slip_id=slip.id, type=m.kind if m.kind != "komponen" else m.code,
                code=m.code, name=m.note, qty=m.qty, rate=None, amount=m.amount,
                calc_text=_manual_calc_text(m, catalog), no_checkin=False, order_index=order,
            ))
            order += 1
        if p.person_type == "coach":
            total_coach += result.total
        else:
            total_staff += result.total
        for ln in result.lines:
            if ln.type == "bonus" or ln.code in ("emas", "perak", "perunggu"):
                total_bonus += ln.amount
            if ln.amount < 0:
                total_potongan += ln.amount
        for m in result.manual:
            if m.kind == "bonus" or m.code in ("emas", "perak", "perunggu"):
                total_bonus += m.amount
            if m.amount < 0:
                total_potongan += m.amount

    run.status = "diajukan"
    run.submitted_by = actor_id
    run.submitted_at = datetime.now(CLUB_TZ).replace(tzinfo=None)
    run.total = total_coach + total_staff
    run.total_coach = total_coach
    run.total_staff = total_staff
    run.total_bonus = total_bonus
    run.total_potongan = total_potongan
    await db.commit()
    await db.refresh(run, attribute_names=["slips"])
    return await get_period(db, period_start)


async def approve_run(db: AsyncSession, period_start: date, actor_id: uuid.UUID | None) -> dict:
    run0 = await get_or_create_run(db, period_start)
    run = await _lock_run(db, run0.id)
    if run.status != "diajukan":
        raise _error("PAYROLL_RUN_NOT_SUBMITTED", "Periode ini belum diajukan ke Owner.", 409)
    run.status = "disetujui"
    run.approved_by = actor_id
    run.approved_at = datetime.now(CLUB_TZ).replace(tzinfo=None)
    run.returned_note = None
    await db.commit()
    await db.refresh(run, attribute_names=["slips"])

    period_label = f"{run.period_start.isoformat()} – {run.period_end.isoformat()}"
    for slip in run.slips:
        user_id = None
        if slip.coach_profile_id:
            coach = await db.get(CoachProfile, slip.coach_profile_id)
            user_id = coach.user_id if coach else None
        elif slip.staff_member_id:
            staff = await db.get(StaffMember, slip.staff_member_id)
            user_id = staff.user_id if staff else None
        if user_id:
            await create_notification(
                db, user_id, "Slip honor tersedia",
                f"Slip honor {period_label} sudah tersedia.", type="info",
            )
    return await get_period(db, period_start)


async def return_run(db: AsyncSession, period_start: date, note: str, actor_id: uuid.UUID | None) -> dict:
    run0 = await get_or_create_run(db, period_start)
    run = await _lock_run(db, run0.id)
    if run.status != "diajukan":
        raise _error("PAYROLL_RUN_NOT_SUBMITTED", "Periode ini belum diajukan ke Owner.", 409)
    for slip in list(run.slips):
        await db.delete(slip)
    run.status = "draf"
    run.submitted_by = None
    run.submitted_at = None
    run.returned_note = note
    run.total = run.total_coach = run.total_staff = run.total_bonus = run.total_potongan = None
    await db.commit()
    return await get_period(db, period_start)


# ═══════════════════════════════════════════════════════════════════════════
# Previous periods list
# ═══════════════════════════════════════════════════════════════════════════


async def list_periods(db: AsyncSession, limit: int) -> list[dict]:
    await contract_service._ensure_default_settings(db)
    versions = await contract_service._all_settings(db)
    today = club_today()
    past_versions = sorted((v for v in versions if v.effective_from <= today), key=lambda v: v.effective_from)

    periods: list[tuple[date, date, date, str, str]] = []
    cursor = past_versions[0].effective_from
    guard = 0
    while guard < 1000:
        guard += 1
        active = max((v for v in past_versions if v.effective_from <= cursor), key=lambda v: v.effective_from)
        start, end = period_for(active.cycle, active.cutoff, active.effective_from, cursor)
        payday = payday_for(active.cycle, active.payday, end)
        periods.append((start, end, payday, active.cycle, active.cutoff))
        if end >= today:
            break
        cursor = next_period_start(end)

    periods = periods[-limit:]
    periods.reverse()

    out = []
    for start, end, _payday, _cycle, _cutoff in periods:
        run = await _run_by_start(db, start)
        if run is None:
            out.append({"start": start, "end": end, "status": "draf", "total": None})
        else:
            out.append({"start": start, "end": end, "status": run.status, "total": run.total})
    return out


# ═══════════════════════════════════════════════════════════════════════════
# Access helpers (mirrors contract_service's contract access rules)
# ═══════════════════════════════════════════════════════════════════════════


async def person_access(
    db: AsyncSession, user_id: uuid.UUID, person_type: str, person_id: uuid.UUID, run: PayrollRun,
) -> tuple[bool, bool]:
    """Returns (may_read, may_see_full_bank). Self may only read after the
    run is `disetujui` (contract: "self-after-approval").
    """
    is_reader = await has_permission(db, user_id, "payroll.read")
    self_ = await is_self(db, user_id, person_type, person_id)
    if is_reader:
        show_bank = await has_permission(db, user_id, "payroll.bank.read") or self_
        return True, show_bank
    if self_ and run.status == "disetujui":
        return True, True
    return False, False
