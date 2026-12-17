"""Starting curriculum categories (PRD v1.3, F-13a).

Seeded once, into an empty table. After that the club owns the data: a
subcategory an admin deleted must not come back on the next restart, which
is what an every-boot upsert would do.
"""
import logging
import re

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.curriculum import CurriculumCategory

logger = logging.getLogger(__name__)


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


# Colours and icons follow design v3 (board 07/08).
# (name, measurement, required) per subcategory; None = inherit the category.
CURRICULUM_CATEGORIES = [
    {
        "name": "Teknik", "color": "#1b1c1e", "icon": "Footprints",
        "measurement": "rubric", "required": True,
        "children": [
            ("Posisi & keseimbangan", None, None),
            ("Jatuh & bangun aman", None, None),
            ("Pengereman", None, None),
            ("Dorongan & meluncur", None, None),
            ("Meluncur mundur", None, None),
            ("Belok & crossover", None, None),
            ("Transisi", None, None),
            ("Start", "rubric_time", None),
            ("Taktik lomba", "rubric_time", None),
            # Scored, but never a gate: most athletes are children.
            ("Mental", "scale", False),
        ],
    },
    {
        "name": "Trik", "color": "#5b87a8", "icon": "Sparkles",
        "measurement": "rubric_count", "required": True,
        "children": [("Slalom cone", None, None), ("Lompatan", None, None), ("Sliding", None, None)],
    },
    {
        "name": "Fisik", "color": "#1f7d52", "icon": "Zap",
        "measurement": "numeric", "required": True,
        "children": [
            ("Kekuatan", None, None),
            ("Daya ledak", None, None),
            ("Daya tahan", None, None),
            ("Kecepatan & sprint", None, None),
            ("Kelincahan", None, None),
            ("Keseimbangan & koordinasi", None, None),
            ("Kelenturan", None, None),
        ],
    },
    {
        "name": "Pemanasan, Pendinginan & Pemulihan", "color": "#96731a", "icon": "Sun",
        "measurement": "none", "required": False,
        "children": [
            ("Pemanasan dinamis", None, None),
            ("Peregangan", None, None),
            ("Pendinginan", None, None),
            ("Pemulihan", None, None),
        ],
    },
    {
        "name": "Tambahan / Pengayaan", "color": "#6c6e70", "icon": "Plus",
        "measurement": "none", "required": False,
        "children": [
            ("Perawatan perlengkapan", None, None),
            ("Gizi & hidrasi", None, None),
            ("Peraturan lomba", None, None),
            ("Materi tamu/workshop", None, None),
        ],
    },
]


async def _insert(db: AsyncSession, row: CurriculumCategory) -> CurriculumCategory | None:
    """Commit one row; if another worker won the race, return theirs."""
    db.add(row)
    try:
        await db.commit()
        await db.refresh(row)
        return row
    except IntegrityError:
        await db.rollback()
        return (
            await db.execute(select(CurriculumCategory).where(CurriculumCategory.code == row.code))
        ).scalar_one_or_none()


async def seed_curriculum_categories(db: AsyncSession) -> None:
    count = (await db.execute(select(func.count(CurriculumCategory.id)))).scalar_one()
    if count:
        return

    for i, cat in enumerate(CURRICULUM_CATEGORIES):
        code = slugify(cat["name"])
        parent = await _insert(
            db,
            CurriculumCategory(
                code=code, name=cat["name"], color=cat["color"], icon=cat["icon"],
                default_measurement=cat["measurement"], default_required=cat["required"],
                order_index=i,
            ),
        )
        if parent is None:
            logger.warning("curriculum seed: category %s could not be created; skipping its subcategories", code)
            continue
        for j, (name, measurement, required) in enumerate(cat["children"]):
            child = await _insert(
                db,
                CurriculumCategory(
                    parent_id=parent.id, code=f"{code}-{slugify(name)}", name=name,
                    color=cat["color"], icon=cat["icon"],
                    default_measurement=measurement or cat["measurement"],
                    default_required=cat["required"] if required is None else required,
                    order_index=j,
                ),
            )
            if child is None:
                logger.warning("curriculum seed: subcategory %s/%s could not be created", code, name)
