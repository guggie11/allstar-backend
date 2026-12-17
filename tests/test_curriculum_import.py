"""Importing the club's curriculum workbook (app.cli.import_curriculum).

Runs against a throwaway top-level category so the shared test database keeps
its seeded subcategories. What must hold: subcategories become the
workbook's (old empty ones deleted, old used ones switched off); materials
are matched by code so a second run updates instead of duplicating;
"Membuka materi" adds the reverse prerequisite; links that would break the
app's rules are skipped and reported, never forced.
"""
import uuid

import pytest
from sqlalchemy import select

from app.cli.import_curriculum import import_curriculum
from app.core.curriculum_seed import seed_curriculum_categories
from app.core.training_seed import seed_training
from app.models.curriculum import CurriculumCategory, CurriculumMaterial, CurriculumReference
from app.models.training import TrainingDiscipline, TrainingTier


def _material(code, cat, sub, tier, **extra):
    return {
        "code": code, "category": cat, "subcategory": sub, "name": f"{code} {uuid.uuid4().hex[:4]}",
        "modality": "skates", "tier": tier, "disciplines": [], "age_group": None,
        "measurement": "rubric", "required": True, "is_active": True, "objective": "Tujuan",
        "steps": ["Satu", "Dua"], "mistakes": [{"mistake": "Lutut lurus", "cue": "Tekuk"}],
        "rubric": ["a", "b", "c", "d"], "risk": "low", "protective_gear": "Helm",
        "equipment": "Cone", "dose": "5 mnt · 3 set", "video_note": "Rekam dari samping",
        "prerequisites": [], "prerequisite_note": None, "unlocks": [], "sources": "S1",
        "safety_notes": "Pelan dulu", **extra,
    }


@pytest.fixture
async def sandbox(test_db):
    """A top-level category of our own, with one old used and one old empty subcategory."""
    await seed_curriculum_categories(test_db)
    await seed_training(test_db)
    tag = uuid.uuid4().hex[:6]
    top = CurriculumCategory(id=uuid.uuid4(), code=f"uji-{tag}", name=f"Uji {tag}",
                             default_measurement="rubric", default_required=True)
    test_db.add(top)
    await test_db.flush()
    used = CurriculumCategory(id=uuid.uuid4(), parent_id=top.id, code=f"uji-{tag}-lama",
                              name="Lama terpakai", default_measurement="rubric")
    empty = CurriculumCategory(id=uuid.uuid4(), parent_id=top.id, code=f"uji-{tag}-kosong",
                               name="Lama kosong", default_measurement="rubric")
    test_db.add_all([used, empty])
    await test_db.flush()
    pemula = (await test_db.execute(select(TrainingTier).where(TrainingTier.name == "Pemula"))).scalar_one()
    test_db.add(CurriculumMaterial(id=uuid.uuid4(), subcategory_id=used.id, tier_id=pemula.id,
                                   name=f"Lama {tag}"))
    await test_db.commit()
    return top, tag


async def _children(db, top):
    rows = (await db.execute(select(CurriculumCategory).where(CurriculumCategory.parent_id == top.id))).scalars()
    return {r.name: r for r in rows}


@pytest.mark.asyncio
async def test_subcategories_and_materials_follow_the_workbook(test_db, sandbox):
    top, tag = sandbox
    c = top.name
    data = {
        "subcategories": {c: ["Baru A", "Baru B"]},
        "references": [{"code": f"Z{tag[:3]}", "title": "Buku", "author": "Klub", "year": "2026",
                        "used_for": "Uji", "url": "https://example.com"}],
        "materials": [
            _material(f"A{tag[:3]}-01", c, "Baru A", "Pemula",
                      disciplines=["General Inline Skating", "Freestyle Slides"], age_group="6–9"),
            _material(f"A{tag[:3]}-02", c, "Baru B", "Menengah", prerequisites=[f"A{tag[:3]}-01"],
                      prerequisite_note="Mampu berhenti", unlock_note="Simulasi lomba"),
        ],
    }
    report = await import_curriculum(test_db, data)
    await test_db.commit()

    subs = await _children(test_db, top)
    assert subs["Baru A"].is_active and subs["Baru B"].is_active
    assert subs["Baru A"].default_measurement == "rubric"
    assert "Lama kosong" not in subs, "an old empty subcategory is deleted"
    assert subs["Lama terpakai"].is_active is False, "an old used one is switched off, not deleted"
    assert report.counts["materi baru"] == 2

    first = (await test_db.execute(
        select(CurriculumMaterial).where(CurriculumMaterial.code == f"A{tag[:3]}-01"))).scalar_one()
    second = (await test_db.execute(
        select(CurriculumMaterial).where(CurriculumMaterial.code == f"A{tag[:3]}-02"))).scalar_one()
    await test_db.refresh(first, ["disciplines"])
    await test_db.refresh(second, ["prerequisites"])
    assert {d.name for d in first.disciplines} == {"General Inline Skating", "Freestyle Slides"}
    assert (first.age_group, first.modality, first.video_note, first.sources) == ("6–9", "skates", "Rekam dari samping", "S1")
    assert first.mistakes == [{"mistake": "Lutut lurus", "cue": "Tekuk"}]
    assert [p.id for p in second.prerequisites] == [first.id]
    assert (second.prerequisite_note, second.unlock_note) == ("Mampu berhenti", "Simulasi lomba")
    ref = (await test_db.execute(
        select(CurriculumReference).where(CurriculumReference.code == f"Z{tag[:3]}"))).scalar_one()
    assert ref.title == "Buku"


@pytest.mark.asyncio
async def test_running_again_updates_instead_of_duplicating(test_db, sandbox):
    top, tag = sandbox
    c = top.name
    item = _material(f"B{tag[:3]}-01", c, "Satu", "Pemula")
    await import_curriculum(test_db, {"subcategories": {c: ["Satu"]}, "materials": [item]})
    await test_db.commit()

    # A renamed material is still the same material: it is matched by code.
    item = {**item, "name": item["name"] + " (revisi)", "objective": "Tujuan baru", "is_active": False}
    report = await import_curriculum(test_db, {"subcategories": {c: ["Satu"]}, "materials": [item]})
    await test_db.commit()

    rows = list((await test_db.execute(
        select(CurriculumMaterial).where(CurriculumMaterial.code == f"B{tag[:3]}-01"))).scalars())
    assert len(rows) == 1
    await test_db.refresh(rows[0])
    assert (rows[0].objective, rows[0].is_active) == ("Tujuan baru", False)
    assert report.counts["materi diperbarui"] == 1 and report.counts["materi baru"] == 0
    assert len(await _children(test_db, top)) == 2  # "Satu" + the old used one


@pytest.mark.asyncio
async def test_unlocks_add_the_reverse_prerequisite_and_bad_links_are_skipped(test_db, sandbox):
    top, tag = sandbox
    c, k = top.name, tag[:3]
    data = {
        "subcategories": {c: ["S"]},
        "materials": [
            # P1 says it unlocks P2: P2 must get P1 as a prerequisite.
            _material(f"C{k}-01", c, "S", "Pemula", unlocks=[f"C{k}-02", f"C{k}-07"]),
            _material(f"C{k}-02", c, "S", "Pemula"),
            # A Pemula material cannot need a Mahir one.
            _material(f"C{k}-03", c, "S", "Mahir"),
            _material(f"C{k}-04", c, "S", "Pemula", prerequisites=[f"C{k}-03"]),
            # 07 needs 01 or 02 (either one): 01 says it unlocks 07, still no link.
            _material(f"C{k}-07", c, "S", "Pemula", optional_prerequisites=[f"C{k}-01", f"C{k}-02"],
                      prerequisite_note=f"Salah satu dari C{k}-01 atau C{k}-02"),
            # A loop: 05 needs 06 and 06 needs 05; only the first link stays.
            _material(f"C{k}-05", c, "S", "Pemula", prerequisites=[f"C{k}-06"]),
            _material(f"C{k}-06", c, "S", "Pemula", prerequisites=[f"C{k}-05"]),
        ],
    }
    report = await import_curriculum(test_db, data)
    await test_db.commit()

    rows = {m.code: m for m in (await test_db.execute(
        select(CurriculumMaterial).where(CurriculumMaterial.code.like(f"C{k}-%")))).scalars()}
    for m in rows.values():
        await test_db.refresh(m, ["prerequisites"])
    pre = {code: {p.code for p in m.prerequisites} for code, m in rows.items()}
    assert pre[f"C{k}-02"] == {f"C{k}-01"}
    assert pre[f"C{k}-04"] == set()
    assert pre[f"C{k}-07"] == set(), "an either-or prerequisite stays a note"
    assert len(pre[f"C{k}-05"] | pre[f"C{k}-06"]) == 1
    assert report.counts["prasyarat dilewati"] == 2
    assert any("level lebih tinggi" in line for line in report.lines)
    assert any("melingkar" in line for line in report.lines)


@pytest.mark.asyncio
async def test_disciplines_become_the_world_skate_names(test_db, sandbox):
    """Old names are renamed in place, so class levels keep pointing at them."""
    rows = {d.name: d for d in (await test_db.execute(select(TrainingDiscipline))).scalars()}
    old = rows.get("Freestyle Slides")
    old_id = old.id
    old.name = "Battle Slide"
    await test_db.commit()

    await import_curriculum(test_db, {"subcategories": {}, "materials": []})
    await test_db.commit()

    renamed = (await test_db.execute(
        select(TrainingDiscipline).where(TrainingDiscipline.id == old_id))).scalar_one()
    await test_db.refresh(renamed)
    assert renamed.name == "Freestyle Slides"
    names = {d.name for d in (await test_db.execute(select(TrainingDiscipline))).scalars()}
    assert {"General Inline Skating", "Classic Freestyle Slalom", "Speed Slalom",
            "Inline Speed Skating", "Freestyle Slides"} <= names
    assert "Battle Slide" not in names


@pytest.mark.asyncio
async def test_a_too_long_field_is_refused_before_anything_is_written(test_db, sandbox):
    top, tag = sandbox
    c = top.name
    item = _material(f"D{tag[:3]}-01", c, "Panjang", "Pemula", unlock_note="x" * 301)
    with pytest.raises(SystemExit, match=f"D{tag[:3]}-01: unlock_note 301 karakter, batas 300"):
        await import_curriculum(test_db, {"subcategories": {c: ["Panjang"]}, "materials": [item]})
    await test_db.rollback()
    assert "Panjang" not in await _children(test_db, top)
