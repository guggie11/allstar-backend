"""Import the club's curriculum workbook into the app.

    python -m app.cli.import_curriculum kurikulum.json [--dry-run]

The JSON comes from scripts/curriculum_xlsx_to_json.py. One transaction:

1. disciplines become the World Skate names the workbook uses (renaming the
   old ones keeps the class levels that point at them);
2. each category's subcategories become the workbook's; old ones without
   materials are deleted, old ones with materials are switched off;
3. references are added or updated by code;
4. materials are added or updated by code, then their prerequisites are
   rebuilt from both "Prasyarat" and "Membuka materi". A link that would
   break a rule (prerequisite from a higher level, or a loop) is skipped and
   reported, never forced.

Running it again with a revised workbook updates the same materials.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import uuid
from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import AsyncSessionLocal
from app.models.curriculum import (
    CurriculumCategory,
    CurriculumMaterial,
    CurriculumReference,
    MaterialPrerequisite,
)
from app.models.training import TrainingDiscipline, TrainingTier

logger = logging.getLogger(__name__)

#: World Skate disciplines, in display order, with the old name each replaces.
DISCIPLINES = [
    ("General Inline Skating", "Beginner", "#2e9e6b",
     "Skating umum: keselamatan, keseimbangan, stride, belok, dan pengereman"),
    ("Classic Freestyle Slalom", "Classic Slalom", "#5b87a8",
     "Rangkaian trik di antara cone, dinilai teknik dan gaya"),
    ("Speed Slalom", "Speed Slalom", "#1b1c1e",
     "Slalom satu kaki secepat mungkin, dinilai waktu"),
    ("Inline Speed Skating", None, "#7ba7c7",
     "Balap kecepatan di lintasan dan jalan raya"),
    ("Freestyle Slides", "Battle Slide", "#d8452a",
     "Slide dan pengereman kompetitif, termasuk battle slide"),
]

MATERIAL_FIELDS = (
    "name", "modality", "age_group", "measurement", "required", "is_active", "objective",
    "steps", "mistakes", "rubric", "risk", "protective_gear", "equipment", "dose",
    "video_note", "prerequisite_note", "unlock_note", "sources", "safety_notes",
)


def _too_long(item: dict) -> list[str]:
    """Fields longer than their column, named per material code.

    Checked before anything is written, so a revised workbook fails with the
    codes to fix instead of a raw database error halfway through.
    """
    columns = CurriculumMaterial.__table__.c
    problems = []
    for key in ("code", "name", *MATERIAL_FIELDS):
        value, limit = item.get(key), getattr(columns[key].type, "length", None)
        if isinstance(value, str) and limit and len(value) > limit:
            problems.append(f"{item.get('code')}: {key} {len(value)} karakter, batas {limit}")
    return problems


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.counts: dict[str, int] = defaultdict(int)

    def count(self, key: str, n: int = 1) -> None:
        self.counts[key] += n

    def note(self, line: str) -> None:
        self.lines.append(line)


async def _disciplines(db: AsyncSession, report: Report) -> dict[str, TrainingDiscipline]:
    rows = {r.name.lower(): r for r in (await db.execute(select(TrainingDiscipline))).scalars()}
    wanted = set()
    for i, (name, old, color, desc) in enumerate(DISCIPLINES):
        wanted.add(name.lower())
        row = rows.get(name.lower())
        if row is None and old and old.lower() in rows and old.lower() not in wanted:
            row = rows.pop(old.lower())
            report.note(f"disiplin '{row.name}' diganti nama menjadi '{name}'")
            report.count("disiplin diganti nama")
            row.name = name
        if row is None:
            row = TrainingDiscipline(id=uuid.uuid4(), name=name, color=color)
            db.add(row)
            report.count("disiplin baru")
        row.description, row.order_index, row.is_active = desc, i, True
        rows[name.lower()] = row
    await db.flush()
    return {r.name: r for r in rows.values() if r.name.lower() in wanted}


async def _subcategories(
    db: AsyncSession, wanted: dict[str, list[str]], report: Report
) -> dict[tuple[str, str], CurriculumCategory]:
    rows = list((await db.execute(select(CurriculumCategory))).scalars())
    tops = {r.name.lower(): r for r in rows if r.parent_id is None}
    codes = {r.code for r in rows}
    out: dict[tuple[str, str], CurriculumCategory] = {}
    for cat_name, subs in wanted.items():
        top = tops.get(cat_name.lower())
        if top is None:
            raise SystemExit(f"kategori '{cat_name}' tidak ada di aplikasi")
        existing = {r.name.lower(): r for r in rows if r.parent_id == top.id}
        for j, name in enumerate(subs):
            sub = existing.pop(name.lower(), None)
            if sub is None:
                code, n = f"{top.code}-{_slug(name)}", 2
                while code in codes:
                    code, n = f"{top.code}-{_slug(name)}-{n}", n + 1
                codes.add(code)
                sub = CurriculumCategory(
                    id=uuid.uuid4(), parent_id=top.id, code=code, name=name, color=top.color,
                    icon=top.icon, default_measurement=top.default_measurement,
                    default_required=top.default_required,
                )
                db.add(sub)
                report.count("subkategori baru")
            sub.order_index, sub.is_active = j, True
            out[(cat_name, name)] = sub
        for old in existing.values():
            used = (
                await db.execute(
                    select(func.count()).where(CurriculumMaterial.subcategory_id == old.id)
                )
            ).scalar_one()
            if used:
                old.is_active = False
                report.note(f"subkategori '{top.name} › {old.name}' masih berisi {used} materi: dinonaktifkan")
                report.count("subkategori lama dinonaktifkan")
            else:
                await db.delete(old)
                report.count("subkategori lama dihapus")
    await db.flush()
    return out


async def _references(db: AsyncSession, refs: list[dict], report: Report) -> None:
    rows = {r.code: r for r in (await db.execute(select(CurriculumReference))).scalars()}
    for ref in refs:
        row = rows.get(ref["code"])
        if row is None:
            row = CurriculumReference(id=uuid.uuid4(), code=ref["code"], title=ref["title"])
            db.add(row)
            report.count("referensi baru")
        else:
            report.count("referensi diperbarui")
        for key in ("author", "title", "year", "used_for", "url"):
            setattr(row, key, ref.get(key))


async def import_curriculum(db: AsyncSession, data: dict) -> Report:
    report = Report()
    problems = [p for item in data["materials"] for p in _too_long(item)]
    if problems:
        raise SystemExit("Isian terlalu panjang:\n  " + "\n  ".join(problems))
    discs = await _disciplines(db, report)
    subs = await _subcategories(db, data["subcategories"], report)
    await _references(db, data.get("references", []), report)

    tiers = list((await db.execute(select(TrainingTier).order_by(TrainingTier.order_index))).scalars())
    tier_by_name = {t.name.lower(): t for t in tiers}
    rank = {t.id: i for i, t in enumerate(tiers)}

    # Collections are replaced below; load them now (async sessions cannot lazy-load).
    existing = list((await db.execute(
        select(CurriculumMaterial).options(
            selectinload(CurriculumMaterial.disciplines),
            selectinload(CurriculumMaterial.prerequisites),
        )
    )).scalars())
    by_code = {m.code: m for m in existing if m.code}
    by_name = {m.name.lower(): m for m in existing}

    imported: dict[str, CurriculumMaterial] = {}
    for i, item in enumerate(data["materials"]):
        tier = tier_by_name.get(item["tier"].lower())
        if tier is None:
            raise SystemExit(f"{item['code']}: level '{item['tier']}' tidak ada di aplikasi")
        row = by_code.get(item["code"])
        clash = by_name.get(item["name"].lower())
        if row is None and clash is not None:
            if clash.code and clash.code != item["code"]:
                raise SystemExit(f"{item['code']}: nama '{item['name']}' sudah dipakai {clash.code}")
            row = clash  # a material typed in by hand: adopt it
        if row is None:
            # Empty collection now, so assigning it after the flush needs no load.
            row = CurriculumMaterial(id=uuid.uuid4(), prerequisites=[])
            db.add(row)
            report.count("materi baru")
        else:
            report.count("materi diperbarui")
        row.code = item["code"]
        row.subcategory_id = subs[(item["category"], item["subcategory"])].id
        row.tier_id = tier.id
        row.order_index = i
        for key in MATERIAL_FIELDS:
            setattr(row, key, item.get(key))
        row.disciplines = [discs[name] for name in item["disciplines"]]
        imported[item["code"]] = row
    await db.flush()

    # Prerequisites: "Prasyarat" plus the reverse of "Membuka materi".
    # An either-or prerequisite ("TK-13 atau TK-15") stays a note on the
    # material, so the other side's "Membuka materi" must not link it either.
    optional = {
        (item["code"], p) for item in data["materials"] for p in item.get("optional_prerequisites", [])
    }
    wanted: list[tuple[str, str]] = []
    for item in data["materials"]:
        wanted += [(item["code"], p) for p in item["prerequisites"]]
        wanted += [(u, item["code"]) for u in item["unlocks"] if (u, item["code"]) not in optional]
    imported_ids = {m.id for m in imported.values()}
    graph: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for link in (await db.execute(select(MaterialPrerequisite))).scalars():
        if link.material_id not in imported_ids:
            graph[link.material_id].add(link.prerequisite_id)

    def reaches(start: uuid.UUID, target: uuid.UUID) -> bool:
        seen, stack = set(), [start]
        while stack:
            node = stack.pop()
            if node == target:
                return True
            if node not in seen:
                seen.add(node)
                stack.extend(graph.get(node, ()))
        return False

    links: dict[uuid.UUID, list[CurriculumMaterial]] = defaultdict(list)
    for code, pre in dict.fromkeys(wanted):
        if code not in imported or pre not in imported:
            report.note(f"{code} → {pre}: kode tidak ada di workbook, dilewati")
            continue
        m, p = imported[code], imported[pre]
        if rank[p.tier_id] > rank[m.tier_id]:
            report.note(
                f"{code} ({item_tier(m, tiers)}) butuh {pre} ({item_tier(p, tiers)}): "
                "prasyarat dari level lebih tinggi, dilewati"
            )
            report.count("prasyarat dilewati")
            continue
        if reaches(p.id, m.id):
            report.note(f"{code} butuh {pre}: membuat prasyarat melingkar, dilewati")
            report.count("prasyarat dilewati")
            continue
        graph[m.id].add(p.id)
        links[m.id].append(p)
    for m in imported.values():
        m.prerequisites = links.get(m.id, [])
        report.count("tautan prasyarat", len(m.prerequisites))
    await db.flush()
    return report


def item_tier(material: CurriculumMaterial, tiers: list[TrainingTier]) -> str:
    return next((t.name for t in tiers if t.id == material.tier_id), "?")


async def main(path: str, dry_run: bool) -> None:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    async with AsyncSessionLocal() as db:
        report = await import_curriculum(db, data)
        if dry_run:
            await db.rollback()
        else:
            await db.commit()
    print("UJI COBA (tidak disimpan)" if dry_run else "TERSIMPAN")
    for key, n in sorted(report.counts.items()):
        print(f"  {key}: {n}")
    for line in report.lines:
        print("  -", line)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Import the curriculum workbook JSON.")
    parser.add_argument("path")
    parser.add_argument("--dry-run", action="store_true", help="report only, save nothing")
    args = parser.parse_args()
    asyncio.run(main(args.path, args.dry_run))
