"""Starting training reference data (PRD v1.4, design v3).

Each table is filled once, while it is empty; after that the club owns it.
Coaches are not seeded: they are real people the club assigns itself.
"""
import logging
import uuid
from datetime import time

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.training import (
    ClassLevel,
    Program,
    ProgramSlot,
    TrainingDiscipline,
    TrainingTier,
    Venue,
)

logger = logging.getLogger(__name__)

# World Skate discipline names, as in the club's curriculum workbook.
DISCIPLINES = [
    ("General Inline Skating", "#2e9e6b", "Skating umum: keselamatan, keseimbangan, stride, belok, dan pengereman"),
    ("Classic Freestyle Slalom", "#5b87a8", "Rangkaian trik di antara cone, dinilai teknik dan gaya"),
    ("Speed Slalom", "#1b1c1e", "Slalom satu kaki secepat mungkin, dinilai waktu"),
    ("Inline Speed Skating", "#7ba7c7", "Balap kecepatan di lintasan dan jalan raya"),
    ("Freestyle Slides", "#d8452a", "Slide dan pengereman kompetitif, termasuk battle slide"),
]

TIERS = [
    ("Pemula", "#2e9e6b", "Pengenalan & keselamatan"),
    ("Menengah", "#5b87a8", "Elite · pembinaan teknik & slalom"),
    ("Mahir", "#d8452a", "Pro · atlet senior & persiapan lomba"),
]

# name, tier, capacity, disciplines, description,
# move-up requirements (attendance %, required material %, minimum months)
CLASS_LEVELS = [
    ("Swift", "Pemula", 20, ["General Inline Skating"],
     "Kelas dasar untuk pemula: keseimbangan, meluncur, dan berhenti dengan aman.", (75, 100, 3)),
    ("Canopus 1", "Menengah", 8, ["Classic Freestyle Slalom"],
     "Tahap awal Elite, mulai masuk Classic Slalom.", (80, 100, 4)),
    ("Canopus 2", "Menengah", 8, ["Classic Freestyle Slalom", "Speed Slalom"],
     "Classic Slalom lanjutan dan pengenalan Speed Slalom.", (80, 100, 4)),
    ("Canopus 3", "Menengah", 8, ["Speed Slalom"],
     "Fokus Speed Slalom menuju level Pro.", (85, 100, 6)),
    ("Sirius", "Mahir", 20, ["Classic Freestyle Slalom", "Speed Slalom", "Freestyle Slides"],
     "Level puncak: semua disiplin dan persiapan lomba.", (85, 100, 6)),
]
ALL_LEVELS = [row[0] for row in CLASS_LEVELS]

VENUES = [
    ("Lucky Square Lt. 5", "Bandung", "Kelas weekday & weekend"),
    ("Parkir P2 Trans Studio Mall", "Bandung", "Latihan bersama setiap Rabu"),
]

LUCKY = "Lucky Square Lt. 5"
TSM = "Parkir P2 Trans Studio Mall"
OTHER_LEVELS = ["Canopus 1", "Canopus 2", "Canopus 3", "Sirius"]

# name, kind, description, classes that may join,
# slots: (weekday 0=Senin, start, end, venue, level or None=all)
PROGRAMS = [
    ("Reguler Weekday", "regular", "Latihan rutin hari kerja", ALL_LEVELS, [
        (0, time(16), time(18), LUCKY, None),
        (3, time(16), time(18), LUCKY, None),
    ]),
    ("Reguler Weekend", "regular", "Swift sampai 12:00, level lain sampai 14:00", ALL_LEVELS, [
        *[(day, time(10), time(12), LUCKY, "Swift") for day in (5, 6)],
        *[(day, time(10), time(14), LUCKY, lvl) for day in (5, 6) for lvl in OTHER_LEVELS],
    ]),
    ("Privat", "private", "Satu atlet, satu coach; jadwal sesuai janji", ALL_LEVELS, []),
    ("Fun Holiday", "seasonal", "Kelas libur sekolah", ["Swift"], []),
    ("Street Rolling", "event", "Rolling bersama di jalan kota", OTHER_LEVELS, []),
    ("Latihan bersama semua level", "regular", "Setiap Rabu, semua level", ALL_LEVELS, [
        (2, time(18, 30), time(20, 30), TSM, None),
    ]),
]


# Every top-level table of the domain: "fresh install" means all are empty.
# Link tables (class_level_disciplines, training_program_slots) are left out
# because they cannot hold rows without a parent listed here. A new
# top-level training table must be added, or the seed may run over it.
TABLES = (TrainingDiscipline, TrainingTier, Venue, ClassLevel, Program)


async def seed_training(db: AsyncSession) -> None:
    """Fill a fresh install, all or nothing.

    One transaction, and only when every table is empty: later tables point
    at earlier ones, so a worker that saw half of another worker's seed would
    write programs missing the slots of classes it could not see yet. With a
    single commit the loser of a race gets a unique violation and leaves the
    winner's rows alone.
    """
    for model in TABLES:
        if (await db.execute(select(func.count()).select_from(model))).scalar_one():
            return

    rows: list = []
    discs = {}
    for i, (name, color, desc) in enumerate(DISCIPLINES):
        discs[name] = TrainingDiscipline(name=name, color=color, description=desc, order_index=i)
        rows.append(discs[name])
    tier_ids = {}
    for i, (name, color, desc) in enumerate(TIERS):
        tier_ids[name] = uuid.uuid4()
        rows.append(TrainingTier(
            id=tier_ids[name], name=name, color=color, description=desc, order_index=i))
    venue_ids = {}
    for i, (name, address, notes) in enumerate(VENUES):
        venue_ids[name] = uuid.uuid4()
        rows.append(Venue(
            id=venue_ids[name], name=name, address=address, description=notes, order_index=i))
    levels = {}
    for i, (name, tier, capacity, disc_names, desc, (att, mat, months)) in enumerate(CLASS_LEVELS):
        levels[name] = ClassLevel(
            id=uuid.uuid4(), name=name, tier_id=tier_ids[tier], capacity=capacity,
            description=desc, order_index=i, disciplines=[discs[d] for d in disc_names],
            promo_attendance_pct=att, promo_material_pct=mat, promo_min_months=months)
        rows.append(levels[name])
    level_ids = {name: level.id for name, level in levels.items()}
    for i, (name, kind, desc, takes, slots) in enumerate(PROGRAMS):
        rows.append(Program(
            name=name, kind=kind, description=desc, order_index=i,
            levels=[levels[n] for n in takes],
            # "Sesuai janji" (design): Privat has no fixed days at all, as
            # opposed to Fun Holiday/Street Rolling which simply have none
            # chosen yet — both show no slots, but with different text
            # (kontrak kelola-pelatihan-v7.md §1).
            schedule_by_appointment=(name == "Privat"),
            # Keuangan Tahap 1 — Tarif (kontrak tarif.md, owner fix): the
            # tariff matrix only prices Weekday/Weekend/Privat. Fun Holiday
            # and Street Rolling are per-participant "biaya lain" instead
            # (kind seasonal/event already defaults to False); "Latihan
            # bersama semua level" is `kind='regular'` but is explicitly
            # NOT billed separately — it is part of Weekday/Weekend.
            billed_monthly=(kind in ("regular", "private") and name != "Latihan bersama semua level"),
            all_slots=[
                ProgramSlot(
                    weekday=day, start_time=start, end_time=end,
                    venue_id=venue_ids[venue],
                    class_level_id=level_ids[level] if level else None,
                )
                for day, start, end, venue, level in slots
            ],
        ))

    db.add_all(rows)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        logger.info("training seed: another worker seeded first; keeping its rows (%s)", exc.orig)
