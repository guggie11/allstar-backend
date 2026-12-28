"""Honor Tahap 1 catalog seed: the 15 payroll_components rows (contract
§Data). Inserts missing codes only — never overwrites an admin's
`default_rate` edit on an existing row, same "insert-only, preserve the
club's own data" spirit as training_seed.py, but per-row rather than
all-or-nothing since this table may grow new codes across releases.
"""
import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll import PayrollComponent

logger = logging.getLogger(__name__)

# code, name, type, unit, source, audience, order
# Audience decision (documented, contract §Data leaves this implicit):
# codes the contract explicitly marks "(both)" — tr, ev, lm — are both;
# gp (every person needs a base wage) and ks (a cash advance is not
# coach-specific) are also both. Every other code is tied to coaching
# duties (sessions, head-coach allowance, private-session split,
# assessments, competition medals, unauthorized-absence deduction) and is
# coach-only.
COMPONENTS = [
    ("gp", "Gaji pokok", "TETAP", None, "Per orang", "both", 0),
    ("tj", "Tunjangan Head Coach", "TETAP", None, "Tarif bawaan", "coach", 1),
    ("s2", "Sesi reguler 2 jam", "SATUAN", "/sesi", "Tarif bawaan", "coach", 2),
    ("s3", "Sesi reguler 3 jam", "SATUAN", "/sesi", "Tarif bawaan", "coach", 3),
    ("lb", "Latihan bersama", "SATUAN", "/sesi", "Tarif bawaan", "coach", 4),
    ("pv", "Bagi hasil privat", "PERSEN", "%", "% dari iuran", "coach", 5),
    ("as", "Penilaian / asesmen ulang", "SATUAN", "/atlet", "Tarif bawaan", "coach", 6),
    ("tr", "Uang transport", "SATUAN", "/hadir", "Tarif bawaan", "both", 7),
    ("ev", "Honor event", "SATUAN", "/hari", "Tarif bawaan", "both", 8),
    ("lm", "Lembur", "SATUAN", "/jam", "Manual", "both", 9),
    ("emas", "Bonus juara emas", "BONUS", "/medali", "Tarif bawaan", "coach", 10),
    ("perak", "Bonus juara perak", "BONUS", "/medali", "Tarif bawaan", "coach", 11),
    ("perunggu", "Bonus juara perunggu", "BONUS", "/medali", "Tarif bawaan", "coach", 12),
    ("pa", "Potongan absen tanpa izin", "POTONGAN", "/kali", "Tarif bawaan", "coach", 13),
    ("ks", "Kasbon", "POTONGAN", None, "Manual", "both", 14),
]

#: Codes with no catalog default_rate at all — gp is always per-person,
#: ks is manual-only (contract §Data). The service layer's PATCH rejects
#: both of these.
NO_CATALOG_RATE = {"gp", "ks"}


async def seed_payroll_components(db: AsyncSession) -> None:
    existing = set(
        (await db.execute(select(PayrollComponent.code))).scalars().all()
    )
    for code, name, type_, unit, source, audience, order in COMPONENTS:
        if code in existing:
            continue
        db.add(PayrollComponent(
            code=code, name=name, type=type_, unit=unit, source=source,
            audience=audience, default_rate=None, order_index=order,
        ))
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            logger.info("payroll component seed: %s already inserted by another worker (%s)", code, exc.orig)
