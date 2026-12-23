"""Tahap B pendaftaran — asesmen, penempatan & keputusan, laporan (contract tahap-b.md)."""
import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select

from app.api.v1.registration import service
from app.core.curriculum_seed import seed_curriculum_categories
from app.core.security import hash_password
from app.core.training_seed import seed_training
from app.models.audit import AuditLog
from app.models.coach import CoachProfile
from app.models.curriculum import CurriculumCategory, CurriculumMaterial
from app.models.registration import (
    Athlete,
    RegistrantProfile,
    RegistrationAssessment,
    RegistrationAssessmentScore,
    TrialSession,
)
from app.models.training import ClassLevel, Program, ProgramSlot, TrainingTier, Venue
from app.models.user import User
from app.schemas.registration import AthleteIn
from tests.test_admin_registrations import (
    _coach,
    _complete_checks,
    _first_matching_date,
    _registrant,
    _schedule,
    _schedule_and_bring_to_today,
    reviewer,  # noqa: F401  (fixture)
)
from tests.test_admin_registrations import (
    _program as _program_raw,
)
from tests.test_training import actor  # noqa: F401  (fixture)

API = "/api/v1/admin/registrations"


async def _program(test_db, *args, **kwargs):
    """Like test_admin_registrations._program, but seeds training reference
    data first — this file's tests must not depend on another test file
    having already seeded tiers/levels earlier in the run (seed_training is
    a no-op once ANY of its tables is non-empty, e.g. a bare Venue row)."""
    await seed_training(test_db)
    return await _program_raw(test_db, *args, **kwargs)


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    yield
    await test_db.rollback()
    users = [
        u for u, in (await test_db.execute(
            select(User.id).where(
                User.email.like("rev-%@example.com") | User.email.like("coachrev-%@example.com")
                | User.email.like("fk-%@example.com") | User.email.like("fullslot-%@example.com")
            )
        ))
    ]
    progs = [
        p for p, in (await test_db.execute(
            select(Program.id).where(Program.name.like("Tb prog %") | Program.name.like("Rev prog %"))
        ))
    ]
    slots = [s for s, in (await test_db.execute(select(ProgramSlot.id).where(ProgramSlot.program_id.in_(progs))))]
    rev_venue_ids = [
        v for v, in (await test_db.execute(
            select(Venue.id).where(Venue.name.like("Rev venue %") | Venue.name.like("Tb venue %"))
        ))
    ]
    await test_db.execute(delete(Athlete).where(Athlete.account_id.in_(users)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(users)))
    await test_db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await test_db.execute(delete(TrialSession).where(TrialSession.program_slot_id.in_(slots)))
    await test_db.execute(
        delete(TrialSession).where(TrialSession.program_slot_id.is_(None), TrialSession.venue_id.in_(rev_venue_ids))
    )
    await test_db.execute(delete(ProgramSlot).where(ProgramSlot.id.in_(slots)))
    await test_db.execute(delete(Program).where(Program.id.in_(progs)))
    await test_db.execute(delete(CoachProfile).where(CoachProfile.user_id.in_(users)))
    await test_db.execute(delete(Venue).where(Venue.id.in_(rev_venue_ids)))
    mats = [m for m, in (await test_db.execute(select(CurriculumMaterial.id).where(CurriculumMaterial.name.like("Uji TB %"))))]
    await test_db.execute(delete(CurriculumMaterial).where(CurriculumMaterial.id.in_(mats)))
    await test_db.execute(delete(TrainingTier).where(TrainingTier.name.like("Tier Uji %")))
    await test_db.execute(delete(User).where(User.id.in_(users)))
    await test_db.execute(delete(ClassLevel).where(ClassLevel.name.like("Penuh %")))
    await test_db.commit()


# ── Curriculum/tier/level fixtures (shared seed data + ad-hoc materials) ────

async def _curriculum(test_db):
    await seed_training(test_db)
    await seed_curriculum_categories(test_db)
    cats = (await test_db.execute(select(CurriculumCategory))).scalars().all()
    by_code = {c.code: c for c in cats}
    teknik_sub = next(c for c in cats if c.parent_id == by_code["teknik"].id)
    trik_sub = next(c for c in cats if c.parent_id == by_code["trik"].id)
    other_sub = next(c for c in cats if c.parent_id == by_code["pemanasan-pendinginan-pemulihan"].id)
    tiers = {t.name: t for t in (await test_db.execute(select(TrainingTier))).scalars().all()}
    return teknik_sub, trik_sub, other_sub, tiers


async def _material(test_db, subcategory_id, tier_id, is_active=True, name=None):
    m = CurriculumMaterial(
        id=uuid.uuid4(), subcategory_id=subcategory_id, tier_id=tier_id,
        name=name or f"Uji TB {uuid.uuid4().hex[:8]}", is_active=is_active,
    )
    test_db.add(m)
    await test_db.commit()
    await test_db.refresh(m)
    return m


async def _levels(test_db) -> dict[str, ClassLevel]:
    rows = (await test_db.execute(select(ClassLevel).order_by(ClassLevel.order_index))).scalars().all()
    return {lv.name: lv for lv in rows}


# ── Bringing an athlete to each Tahap B stage ───────────────────────────────

async def _to_asesmen(async_client, test_db, headers, prog, slot, coach):
    """pending -> trial scheduled -> attended (stage asesmen)."""
    _, athlete = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, athlete.id)
    await _schedule_and_bring_to_today(async_client, test_db, headers, athlete, slot, coach)
    res = await async_client.post(f"{API}/{athlete.id}/attendance", json={"attended": True}, headers=headers)
    assert res.status_code == 200, res.text
    return athlete


def _scores_body(materials, scores, gear_safe=True, note="Catatan uji asesmen coach."):
    return {
        "scores": [{"material_id": str(m.id), "score": s} for m, s in zip(materials, scores, strict=True)],
        "gear_safe": gear_safe, "note": note,
    }


# ── GET /assessment-materials, GET /levels ──────────────────────────────────

@pytest.mark.asyncio
async def test_assessment_materials_only_teknik_trik_active(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    teknik_sub, trik_sub, other_sub, tiers = await _curriculum(test_db)
    good = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    inactive = await _material(test_db, teknik_sub.id, tiers["Pemula"].id, is_active=False)
    fisik = await _material(test_db, other_sub.id, tiers["Pemula"].id)

    res = await async_client.get(f"{API}/assessment-materials", headers=headers)
    assert res.status_code == 200, res.text
    ids = {m["id"] for m in res.json()["data"]}
    assert str(good.id) in ids
    assert str(inactive.id) not in ids
    assert str(fisik.id) not in ids


@pytest.mark.asyncio
async def test_levels_endpoint_returns_active_levels_ordered(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    await seed_training(test_db)
    res = await async_client.get(f"{API}/levels", headers=headers)
    assert res.status_code == 200, res.text
    names = [lv["name"] for lv in res.json()["data"]]
    assert names == ["Swift", "Canopus 1", "Canopus 2", "Canopus 3", "Sirius"]


# ── PUT /{id}/assessment ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_assessment_wrong_stage_is_409(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    _, athlete = await _registrant(test_db, prog.id)  # stage baru
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    res = await async_client.put(
        f"{API}/{athlete.id}/assessment", json=_scores_body([m], [3]), headers=headers
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "REGISTRATION_STAGE_INVALID"


@pytest.mark.asyncio
async def test_assessment_rejects_fisik_inactive_duplicate_and_bounds(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    athlete = await _to_asesmen(async_client, test_db, headers, prog, slot, coach)
    teknik_sub, _, other_sub, tiers = await _curriculum(test_db)
    ok = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    fisik = await _material(test_db, other_sub.id, tiers["Pemula"].id)
    inactive = await _material(test_db, teknik_sub.id, tiers["Pemula"].id, is_active=False)

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([fisik], [3]), headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "ASSESSMENT_MATERIAL_INVALID"

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([inactive], [3]), headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "ASSESSMENT_MATERIAL_INVALID"

    dup_body = {"scores": [{"material_id": str(ok.id), "score": 3}, {"material_id": str(ok.id), "score": 4}],
                "gear_safe": True, "note": "Catatan"}
    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=dup_body, headers=headers)
    assert res.status_code == 422

    res = await async_client.put(
        f"{API}/{athlete.id}/assessment",
        json={"scores": [{"material_id": str(ok.id), "score": 6}], "gear_safe": True, "note": "Catatan"},
        headers=headers,
    )
    assert res.status_code == 422

    res = await async_client.put(
        f"{API}/{athlete.id}/assessment", json={"scores": [], "gear_safe": True, "note": "Catatan"}, headers=headers
    )
    assert res.status_code == 422

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([ok], [3], note=""), headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_assessment_upsert_replaces_scores_and_advances_to_keputusan(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    athlete = await _to_asesmen(async_client, test_db, headers, prog, slot, coach)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m1 = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    m2 = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m1, m2], [3, 4]), headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["stage"] == "keputusan"
    scores = res.json()["data"]["assessment"]["scores"]
    assert {s["score"] for s in scores} == {3, 4}

    # Upsert: replace with one material only
    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m1], [5]), headers=headers)
    assert res.status_code == 200, res.text
    scores = res.json()["data"]["assessment"]["scores"]
    assert len(scores) == 1 and scores[0]["score"] == 5

    audit = (
        await test_db.execute(select(AuditLog).where(AuditLog.entity_id == str(athlete.id), AuditLog.action == "assessment"))
    ).scalars().all()
    for entry in audit:
        assert "note" not in (entry.new_value or {})
        assert "Catatan" not in str(entry.new_value)


@pytest.mark.asyncio
async def test_assessment_resave_allows_already_scored_material_after_tier_deactivated(
    async_client, test_db, actor, reviewer,  # noqa: F811
):
    """Review finding (MEDIUM): a material already scored for this athlete must
    still be re-savable after its tier is deactivated; a brand-new material
    under that same (now inactive) tier must still be rejected."""
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    athlete = await _to_asesmen(async_client, test_db, headers, prog, slot, coach)
    teknik_sub, _, _, _tiers = await _curriculum(test_db)

    tier = TrainingTier(id=uuid.uuid4(), name=f"Tier Uji {uuid.uuid4().hex[:6]}", order_index=99, is_active=True)
    test_db.add(tier)
    await test_db.commit()
    m_saved = await _material(test_db, teknik_sub.id, tier.id)
    m_new = await _material(test_db, teknik_sub.id, tier.id)

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m_saved], [3]), headers=headers)
    assert res.status_code == 200, res.text

    tier.is_active = False
    await test_db.commit()

    # A brand-new material under the now-inactive tier is still rejected.
    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m_new], [4]), headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "ASSESSMENT_MATERIAL_INVALID"

    # Re-saving the material already scored for this athlete still works.
    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m_saved], [5]), headers=headers)
    assert res.status_code == 200, res.text
    scores = res.json()["data"]["assessment"]["scores"]
    assert len(scores) == 1 and scores[0]["score"] == 5

    # The picker (GET assessment-materials) still excludes the inactive-tier material.
    res = await async_client.get(f"{API}/assessment-materials", headers=headers)
    ids = {m["id"] for m in res.json()["data"]}
    assert str(m_saved.id) not in ids
    assert str(m_new.id) not in ids

    # Sabotage: if the picker's active-tier restriction were accidentally also
    # lifted for GET /assessment-materials, this would start failing.
    eligible = await service._eligible_materials_map(test_db)
    assert str(m_saved.id) not in {str(k) for k in eligible}


@pytest.mark.asyncio
async def test_assessment_resave_still_rejects_material_now_inactive(async_client, test_db, actor, reviewer):  # noqa: F811
    """(a) The re-save allowance only covers a deactivated TIER — a material
    already in the saved assessment that became inactive ITSELF must still
    be rejected, tier or no tier."""
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    athlete = await _to_asesmen(async_client, test_db, headers, prog, slot, coach)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m_saved = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m_saved], [3]), headers=headers)
    assert res.status_code == 200, res.text

    m_saved.is_active = False
    await test_db.commit()

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m_saved], [4]), headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "ASSESSMENT_MATERIAL_INVALID"


@pytest.mark.asyncio
async def test_assessment_resave_still_rejects_material_moved_out_of_teknik_trik(
    async_client, test_db, actor, reviewer,  # noqa: F811
):
    """(b) A material already in the saved assessment whose subcategory moved
    out of Teknik/Trik (e.g. into Fisik/Pemanasan) must still be rejected."""
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    athlete = await _to_asesmen(async_client, test_db, headers, prog, slot, coach)
    teknik_sub, _, other_sub, tiers = await _curriculum(test_db)
    m_saved = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m_saved], [3]), headers=headers)
    assert res.status_code == 200, res.text

    m_saved.subcategory_id = other_sub.id  # moved under a non-Teknik/Trik top category
    await test_db.commit()

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m_saved], [4]), headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "ASSESSMENT_MATERIAL_INVALID"


@pytest.mark.asyncio
async def test_assessment_resave_mixes_inactive_tier_resave_with_new_active_material(
    async_client, test_db, actor, reviewer,  # noqa: F811
):
    """(c) One already-saved material under a now-inactive tier, plus one
    brand-new material under an active tier, in the same PUT -> both stored."""
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    athlete = await _to_asesmen(async_client, test_db, headers, prog, slot, coach)
    teknik_sub, _, _, tiers = await _curriculum(test_db)

    tier = TrainingTier(id=uuid.uuid4(), name=f"Tier Uji {uuid.uuid4().hex[:6]}", order_index=99, is_active=True)
    test_db.add(tier)
    await test_db.commit()
    m_saved = await _material(test_db, teknik_sub.id, tier.id)
    m_new = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)

    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m_saved], [3]), headers=headers)
    assert res.status_code == 200, res.text

    tier.is_active = False
    await test_db.commit()

    res = await async_client.put(
        f"{API}/{athlete.id}/assessment", json=_scores_body([m_saved, m_new], [5, 4]), headers=headers
    )
    assert res.status_code == 200, res.text
    scores = {s["material_id"]: s["score"] for s in res.json()["data"]["assessment"]["scores"]}
    assert scores == {str(m_saved.id): 5, str(m_new.id): 4}


# ── Suggested level vectors (contract §Suggested level) ─────────────────────

def _score_rows(pairs):
    """pairs: list of (tier_order, score) -> objects with .tier_order/.score."""
    return [SimpleNamespace(tier_order=o, score=s) for o, s in pairs]


def test_suggested_level_vectors():
    tiers = [SimpleNamespace(order_index=i) for i in range(3)]
    levels = [SimpleNamespace(id=i, order_index=i) for i in range(5)]

    def suggest(pairs):
        return service.suggested_level_id(_score_rows(pairs), tiers, levels)

    assert suggest([(0, 4), (0, 3)]) == 1  # t0 avg 3.5 -> L1
    assert suggest([(0, 3), (0, 3)]) == 0  # t0 avg 3.0 -> L0
    assert suggest([(1, 3)]) == 2  # t1 avg 3 -> L2
    assert suggest([(1, 4), (1, 4), (0, 1)]) == 3  # t1 avg 4 -> L3
    assert suggest([(2, 3)]) == 4  # t2 avg 3 -> L4
    assert suggest([(2, 2), (1, 5)]) == 3  # t2<3, t1>=4 -> L3
    assert suggest([]) is None


# ── POST /{id}/decision ──────────────────────────────────────────────────────

async def _to_keputusan(async_client, test_db, headers, prog, slot, coach, materials):
    athlete = await _to_asesmen(async_client, test_db, headers, prog, slot, coach)
    res = await async_client.put(
        f"{API}/{athlete.id}/assessment", json=_scores_body(materials, [3] * len(materials)), headers=headers
    )
    assert res.status_code == 200, res.text
    return athlete


@pytest.mark.asyncio
async def test_decision_terima_requires_active_level_tolak_requires_reason(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    athlete = await _to_keputusan(async_client, test_db, headers, prog, slot, coach, [m])

    res = await async_client.post(f"{API}/{athlete.id}/decision", json={"decision": "terima"}, headers=headers)
    assert res.status_code == 422

    res = await async_client.post(f"{API}/{athlete.id}/decision", json={"decision": "tolak"}, headers=headers)
    assert res.status_code == 422

    levels = await _levels(test_db)
    res = await async_client.post(
        f"{API}/{athlete.id}/decision",
        json={"decision": "terima", "level_id": str(levels["Swift"].id), "note": "Catatan rahasia keputusan"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["stage"] == "selesai"

    audit = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.entity_id == str(athlete.id), AuditLog.action == "decision")
        )
    ).scalars().all()
    assert len(audit) == 1
    assert "note" not in (audit[0].new_value or {})
    assert "Catatan rahasia keputusan" not in str(audit[0].new_value)

    # twice -> 409 ALREADY_DECIDED
    res = await async_client.post(
        f"{API}/{athlete.id}/decision", json={"decision": "terima", "level_id": str(levels["Swift"].id)}, headers=headers
    )
    assert res.status_code == 409 and res.json()["error"]["code"] == "ALREADY_DECIDED"


@pytest.mark.asyncio
async def test_decision_into_a_full_level_is_allowed_and_shows_on_anggota_issues(
    async_client, test_db, actor, reviewer,  # noqa: F811
):
    """Owner decision (Kelas + Anggota Tahap 1): accepting into a level
    already at/over capacity is NOT blocked here — the club would rather
    place the child and catch it afterwards on Anggota's "Perlu tindakan"
    (issue=over_capacity) than refuse an acceptance on a seat count."""
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)

    # A dedicated, already-full level (capacity 1, one active member already in it).
    full_level = ClassLevel(
        id=uuid.uuid4(), name=f"Penuh {uuid.uuid4().hex[:8]}", tier_id=tiers["Pemula"].id,
        order_index=0, capacity=1,
    )
    test_db.add(full_level)
    await test_db.flush()
    parent = User(
        id=uuid.uuid4(), name="Ortu Penuh", email=f"fullslot-{uuid.uuid4().hex[:8]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    test_db.add(parent)
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=parent.id, kind="parent", phone="0812", relation="Ayah"))
    test_db.add(Athlete(
        id=uuid.uuid4(), account_id=parent.id, is_self=False, name="Sudah Di Level",
        birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
        program_id=prog.id, status="active", level_id=full_level.id,
    ))
    await test_db.commit()

    athlete = await _to_keputusan(async_client, test_db, headers, prog, slot, coach, [m])
    res = await async_client.post(
        f"{API}/{athlete.id}/decision",
        json={"decision": "terima", "level_id": str(full_level.id)},
        headers=headers,
    )
    assert res.status_code == 200, res.text  # not 409 LEVEL_FULL: decision never checks capacity

    res = await async_client.post(f"{API}/{athlete.id}/report", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "active"

    members_headers, _ = await actor(["members.read"])
    res = await async_client.get("/api/v1/members?issue=over_capacity", headers=members_headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert str(full_level.id) in {i["level"]["id"] for i in data["items"]}
    assert len([i for i in data["items"] if i["level"]["id"] == str(full_level.id)]) == 2


@pytest.mark.asyncio
async def test_decision_wrong_stage_before_assessment_is_409(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    athlete = await _to_asesmen(async_client, test_db, headers, prog, slot, coach)  # no assessment saved yet
    levels = await _levels(test_db)
    res = await async_client.post(
        f"{API}/{athlete.id}/decision", json={"decision": "terima", "level_id": str(levels["Swift"].id)}, headers=headers
    )
    assert res.status_code == 409 and res.json()["error"]["code"] == "REGISTRATION_STAGE_INVALID"


# ── first_session computation ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_first_session_level_specific_vs_null_slot_and_none(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    await seed_training(test_db)
    from datetime import time as dtime

    levels = await _levels(test_db)
    venue = Venue(id=uuid.uuid4(), name=f"Tb venue {uuid.uuid4().hex[:6]}")
    test_db.add(venue)
    await test_db.flush()
    prog = Program(id=uuid.uuid4(), name=f"Tb prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add(prog)
    await test_db.flush()
    swift_slot = ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=5, start_time=dtime(10), end_time=dtime(12),
                              venue_id=venue.id, class_level_id=levels["Swift"].id)
    any_level_slot = ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=0, start_time=dtime(16), end_time=dtime(18),
                                  venue_id=venue.id, class_level_id=None)
    test_db.add_all([swift_slot, any_level_slot])
    await test_db.commit()

    coach = await _coach(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    athlete = await _to_asesmen(async_client, test_db, headers, prog, swift_slot, coach)
    res = await async_client.put(
        f"{API}/{athlete.id}/assessment", json=_scores_body([m], [3]), headers=headers
    )
    assert res.status_code == 200, res.text

    res = await async_client.post(
        f"{API}/{athlete.id}/decision", json={"decision": "terima", "level_id": str(levels["Swift"].id)}, headers=headers
    )
    assert res.status_code == 200, res.text
    placement = res.json()["data"]["placement"]
    assert placement["first_session"] is not None
    tomorrow = service.club_today()
    assert date.fromisoformat(placement["first_session"]["date"]) >= tomorrow

    # No matching slot at all (level with no slots in this program) -> None
    prog2 = Program(id=uuid.uuid4(), name=f"Tb prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add(prog2)
    await test_db.commit()
    _, athlete2 = await _registrant(test_db, prog2.id)
    await _complete_checks(async_client, headers, athlete2.id)
    none_slot, none_date = await service._first_session(test_db, prog2.id, levels["Swift"].id)
    assert none_slot is None and none_date is None


@pytest.mark.asyncio
async def test_placement_options_one_per_active_level(async_client, test_db, actor, reviewer):  # noqa: F811
    """Step 4 preview: options[] covers every active level, computed with the
    same helpers as the saved decision — level-specific slot, NULL-level
    (every-level) slot, and no slot at all for that program."""
    from datetime import time as dtime

    headers, _ = await reviewer()
    await seed_training(test_db)
    levels = await _levels(test_db)
    venue = Venue(id=uuid.uuid4(), name=f"Tb venue {uuid.uuid4().hex[:6]}")
    test_db.add(venue)
    await test_db.flush()
    prog = Program(id=uuid.uuid4(), name=f"Tb prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add(prog)
    await test_db.flush()
    swift_slot = ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=5, start_time=dtime(10), end_time=dtime(12),
                              venue_id=venue.id, class_level_id=levels["Swift"].id)
    any_level_slot = ProgramSlot(id=uuid.uuid4(), program_id=prog.id, weekday=0, start_time=dtime(16), end_time=dtime(18),
                                  venue_id=venue.id, class_level_id=None)
    test_db.add_all([swift_slot, any_level_slot])
    await test_db.commit()

    coach = await _coach(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    athlete = await _to_keputusan(async_client, test_db, headers, prog, swift_slot, coach, [m])

    res = await async_client.get(f"{API}/{athlete.id}", headers=headers)
    assert res.status_code == 200, res.text
    options = res.json()["data"]["placement"]["options"]
    level_order = ["Swift", "Canopus 1", "Canopus 2", "Canopus 3", "Sirius"]
    assert [o["level_id"] for o in options] == [str(levels[n].id) for n in level_order]

    by_level = {n: o for n, o in zip(level_order, options, strict=True)}
    # Swift: both slots qualify (level-specific + every-level); earliest of the two wins.
    swift_fs = by_level["Swift"]["first_session"]
    assert swift_fs is not None
    tomorrow = service.club_today()
    assert date.fromisoformat(swift_fs["date"]) >= tomorrow
    assert by_level["Swift"]["class_schedule"] is not None
    # Canopus 1: only the every-level (NULL) slot qualifies -> its weekday (Monday).
    canopus1_fs = by_level["Canopus 1"]["first_session"]
    assert canopus1_fs is not None
    assert date.fromisoformat(canopus1_fs["date"]).weekday() == 0
    assert by_level["Canopus 1"]["class_schedule"] is not None

    # Saving a decision for Swift must not blank the preview for the other levels.
    res = await async_client.post(
        f"{API}/{athlete.id}/decision", json={"decision": "terima", "level_id": str(levels["Swift"].id)},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    options_after = res.json()["data"]["placement"]["options"]
    assert len(options_after) == 5
    assert by_level["Canopus 1"]["first_session"] == next(
        o for o in options_after if o["level_id"] == str(levels["Canopus 1"].id)
    )["first_session"]


@pytest.mark.asyncio
async def test_placement_options_none_when_program_has_no_matching_slots(async_client, test_db, actor, reviewer):  # noqa: F811
    """A fresh athlete built directly on an empty-slots program (not migrated
    mid-test), to avoid the shared-session identity-map pitfall of mutating
    an already-loaded ORM object's FK underneath it."""
    headers, _ = await reviewer()
    await seed_training(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)

    empty_prog = Program(id=uuid.uuid4(), name=f"Tb prog {uuid.uuid4().hex[:6]}", kind="regular", is_active=True)
    test_db.add(empty_prog)
    await test_db.flush()

    user = User(
        id=uuid.uuid4(), name="Orang Tua Uji TB", email=f"rev-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
    )
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Anak Uji TB {uuid.uuid4().hex[:6]}",
        birth_date=date(2016, 5, 2), sex="L", experience="none", gear="advice", program_id=empty_prog.id,
        status="trial", reg_no=f"REG-TB-{uuid.uuid4().hex[:6]}", submitted_at=service._now(), media_consent=False,
        trial_attended=True, review_checks={k: True for k in ("data", "setuju", "kontak", "sehat")},
    )
    test_db.add(athlete)
    await test_db.flush()
    assessment = RegistrationAssessment(
        id=uuid.uuid4(), athlete_id=athlete.id, gear_safe=True, note="Catatan uji", assessed_at=service._now(),
    )
    test_db.add(assessment)
    await test_db.flush()
    test_db.add(RegistrationAssessmentScore(
        id=uuid.uuid4(), assessment_id=assessment.id, material_id=m.id, material_name=m.name,
        tier_name="Pemula", tier_order=0, score=3, position=0,
    ))
    await test_db.commit()
    # Detach so the request below does a genuinely fresh load (eager-loading
    # every selectin relationship cleanly) instead of reusing this partially
    # populated Python object through the shared test session's identity map.
    test_db.expunge(athlete)

    res = await async_client.get(f"{API}/{athlete.id}", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["stage"] == "keputusan"
    options = res.json()["data"]["placement"]["options"]
    assert len(options) == 5
    for o in options:
        assert o["first_session"] is None
        assert o["class_schedule"] == "Jadwal diumumkan"  # default text, no slots at all


# ── POST /{id}/report, PATCH /{id}/report ───────────────────────────────────

@pytest.mark.asyncio
async def test_publish_sets_status_level_and_is_idempotent(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    athlete = await _to_keputusan(async_client, test_db, headers, prog, slot, coach, [m])
    levels = await _levels(test_db)
    res = await async_client.post(
        f"{API}/{athlete.id}/decision", json={"decision": "terima", "level_id": str(levels["Swift"].id)}, headers=headers
    )
    assert res.status_code == 200, res.text

    res = await async_client.post(f"{API}/{athlete.id}/report", headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["status"] == "active"
    assert data["placement"]["report_published_at"] is not None

    await test_db.refresh(athlete)
    assert athlete.level_id == levels["Swift"].id

    res = await async_client.post(f"{API}/{athlete.id}/report", headers=headers)
    assert res.status_code == 409 and res.json()["error"]["code"] == "REPORT_ALREADY_PUBLISHED"

    res = await async_client.patch(f"{API}/{athlete.id}/report", json={"called": True}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["placement"]["report_called"] is True


# ── Parent /registration/me: report only once published ────────────────────

@pytest.mark.asyncio
async def test_parent_me_hides_unpublished_shows_published_report(async_client, test_db, actor, reviewer):  # noqa: F811
    from app.core.security import create_access_token

    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    athlete = await _to_keputusan(async_client, test_db, headers, prog, slot, coach, [m])
    levels = await _levels(test_db)
    await async_client.post(
        f"{API}/{athlete.id}/decision", json={"decision": "terima", "level_id": str(levels["Swift"].id)}, headers=headers
    )

    parent_token, _ = create_access_token(str(athlete.account_id))
    parent_headers = {"Authorization": f"Bearer {parent_token}"}
    res = await async_client.get("/api/v1/registration/me", headers=parent_headers)
    assert res.status_code == 200, res.text
    mine = next(a for a in res.json()["data"]["athletes"] if a["id"] == str(athlete.id))
    assert mine["report"] is None  # decided but not published

    res = await async_client.post(f"{API}/{athlete.id}/report", headers=headers)
    assert res.status_code == 200, res.text

    res = await async_client.get("/api/v1/registration/me", headers=parent_headers)
    mine = next(a for a in res.json()["data"]["athletes"] if a["id"] == str(athlete.id))
    assert mine["report"]["result"] == "diterima"
    assert mine["report"]["level"] == "Swift"
    assert len(mine["report"]["scores"]) == 1


@pytest.mark.asyncio
async def test_second_parent_sees_report_only_after_publish(async_client, test_db, actor, reviewer, auth_headers):  # noqa: F811
    """family_owner_id: the second (linked) parent shares the family's athletes
    and must see the same report gating as the owner (contract §Laporan)."""
    from tests.test_family_akses import _user as _family_user

    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    levels = await _levels(test_db)

    owner, _owner_headers = await _family_user(test_db, auth_headers, relation="Ayah")
    linked, linked_headers = await _family_user(test_db, auth_headers, relation="Ibu", family_owner_id=owner.id)

    athlete = Athlete(
        id=uuid.uuid4(), account_id=owner.id, is_self=False, name=f"Anak Keluarga TB {uuid.uuid4().hex[:6]}",
        birth_date=date(2016, 5, 2), sex="L", experience="none", gear="advice", program_id=prog.id,
        status="pending", reg_no=f"REG-FAM-{uuid.uuid4().hex[:4]}", submitted_at=service._now(), media_consent=False,
        review_checks={k: True for k in ("data", "setuju", "kontak", "sehat")},
    )
    test_db.add(athlete)
    await test_db.commit()
    await test_db.refresh(athlete)

    await _schedule_and_bring_to_today(async_client, test_db, headers, athlete, slot, coach)
    res = await async_client.post(f"{API}/{athlete.id}/attendance", json={"attended": True}, headers=headers)
    assert res.status_code == 200, res.text
    res = await async_client.put(f"{API}/{athlete.id}/assessment", json=_scores_body([m], [3]), headers=headers)
    assert res.status_code == 200, res.text
    res = await async_client.post(
        f"{API}/{athlete.id}/decision", json={"decision": "terima", "level_id": str(levels["Swift"].id)},
        headers=headers,
    )
    assert res.status_code == 200, res.text

    res = await async_client.get("/api/v1/registration/me", headers=linked_headers)
    assert res.status_code == 200, res.text
    mine = next(a for a in res.json()["data"]["athletes"] if a["id"] == str(athlete.id))
    assert mine["report"] is None  # decided but not published: second parent sees nothing yet either

    res = await async_client.post(f"{API}/{athlete.id}/report", headers=headers)
    assert res.status_code == 200, res.text

    res = await async_client.get("/api/v1/registration/me", headers=linked_headers)
    mine = next(a for a in res.json()["data"]["athletes"] if a["id"] == str(athlete.id))
    assert mine["report"]["result"] == "diterima"
    assert mine["report"]["level"] == "Swift"


async def _direct_keputusan_athlete(
    test_db, program_id, material, *, former_member=False, former_level_id=None
):
    """An athlete with a saved assessment, stage keputusan, built directly
    (not through HTTP) — for cases that only need placement computed on top
    of known former_member/former_level_id/decision fields."""
    user = User(
        id=uuid.uuid4(), name="Orang Tua Uji TB", email=f"rev-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("Rahasia#2026"), status="active", is_verified=True,
    )
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="081234567890", relation="Ibu"))
    athlete = Athlete(
        id=uuid.uuid4(), account_id=user.id, is_self=False, name=f"Anak Uji TB {uuid.uuid4().hex[:6]}",
        birth_date=date(2016, 5, 2), sex="L", experience="none", gear="advice", program_id=program_id,
        status="trial", reg_no=f"REG-TB-{uuid.uuid4().hex[:6]}", submitted_at=service._now(), media_consent=False,
        trial_attended=True, review_checks={k: True for k in ("data", "setuju", "kontak", "sehat")},
        former_member=former_member, former_level_id=former_level_id,
    )
    test_db.add(athlete)
    await test_db.flush()
    assessment = RegistrationAssessment(
        id=uuid.uuid4(), athlete_id=athlete.id, gear_safe=True, note="Catatan uji", assessed_at=service._now(),
    )
    test_db.add(assessment)
    await test_db.flush()
    test_db.add(RegistrationAssessmentScore(
        id=uuid.uuid4(), assessment_id=assessment.id, material_id=material.id, material_name=material.name,
        tier_name="Pemula", tier_order=0, score=3, position=0,
    ))
    await test_db.commit()
    test_db.expunge(athlete)
    return athlete


# ── level_change (tetap/naik/turun), contract §Owner decision 3 ────────────

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "former_member,former_level_name,decision_level_name,expected",
    [
        (True, "Canopus 1", "Swift", "turun"),
        (True, "Canopus 1", "Canopus 1", "tetap"),
        (True, "Canopus 1", "Canopus 3", "naik"),
        (False, None, "Swift", None),  # not a former member -> null regardless of decision
        (True, None, "Swift", None),  # former member but no former_level_id -> null
    ],
)
async def test_level_change_tetap_naik_turun(
    async_client, test_db, actor, reviewer,  # noqa: F811
    former_member, former_level_name, decision_level_name, expected,
):
    headers, _ = await reviewer()
    await seed_training(test_db)
    levels = await _levels(test_db)
    prog, slot, venue = await _program(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)
    former_level_id = levels[former_level_name].id if former_level_name else None

    athlete = await _direct_keputusan_athlete(
        test_db, prog.id, m, former_member=former_member, former_level_id=former_level_id
    )
    res = await async_client.post(
        f"{API}/{athlete.id}/decision",
        json={"decision": "terima", "level_id": str(levels[decision_level_name].id)},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["placement"]["level_change"] == expected


# ── Former member validation (Daftar) ───────────────────────────────────────

@pytest.mark.asyncio
async def test_former_member_requires_active_level_else_cleared(test_db):
    await seed_training(test_db)
    levels = await _levels(test_db)
    with pytest.raises(ValidationError):
        AthleteIn(
            name="Anak Uji TB", birth_date=date(2016, 1, 1), sex="L", experience="none", gear="advice",
            program_id=uuid.uuid4(), former_member=True,
        )
    body = AthleteIn(
        name="Anak Uji TB", birth_date=date(2016, 1, 1), sex="L", experience="none", gear="advice",
        program_id=uuid.uuid4(), former_member=False, former_level_id=levels["Swift"].id,
    )
    assert body.former_member is False
    assert body.former_level_id is None


# ── List item trial.contacted (owner: "02 Sesi coba" belum dihubungi) ──────

@pytest.mark.asyncio
async def test_list_trial_carries_contacted_flag(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    coach = await _coach(test_db)

    _, not_contacted = await _registrant(test_db, prog.id)
    await _complete_checks(async_client, headers, not_contacted.id)
    d = _first_matching_date(slot, service.club_today())
    res = await _schedule(async_client, headers, not_contacted.id, slot, d, coach.id, contacted=False)
    assert res.status_code == 200, res.text

    prog2, slot2, _ = await _program(test_db)
    _, contacted = await _registrant(test_db, prog2.id)
    await _complete_checks(async_client, headers, contacted.id)
    d2 = _first_matching_date(slot2, service.club_today())
    res = await _schedule(async_client, headers, contacted.id, slot2, d2, coach.id, contacted=True)
    assert res.status_code == 200, res.text

    res = await async_client.get(f"{API}/", headers=headers)
    assert res.status_code == 200, res.text
    items = {i["id"]: i for i in res.json()["data"]["items"]}
    assert items[str(not_contacted.id)]["trial"]["contacted"] is False
    assert items[str(contacted.id)]["trial"]["contacted"] is True


# ── Counts include "keputusan" (contract: Stage has 5 values) ──────────────

@pytest.mark.asyncio
async def test_counts_include_keputusan_and_total_stays_consistent(async_client, test_db, actor, reviewer):  # noqa: F811
    headers, _ = await reviewer()
    prog, slot, venue = await _program(test_db)
    teknik_sub, _, _, tiers = await _curriculum(test_db)
    m = await _material(test_db, teknik_sub.id, tiers["Pemula"].id)

    before = (await async_client.get(f"{API}/", headers=headers)).json()["data"]["counts"]

    await _registrant(test_db, prog.id)  # baru

    # Each trial-bearing athlete gets its OWN program/slot: _schedule_and_bring_to_today
    # moves a session's date to "today", and two athletes sharing one slot would
    # collide on uq_trial_sessions_slot_date the second time this runs.
    jadwal_prog, jadwal_slot, _ = await _program(test_db)
    _, jadwal_athlete = await _registrant(test_db, jadwal_prog.id)
    await _complete_checks(async_client, headers, jadwal_athlete.id)
    await _schedule_and_bring_to_today(async_client, test_db, headers, jadwal_athlete, jadwal_slot, await _coach(test_db))  # jadwal

    asesmen_prog, asesmen_slot, _ = await _program(test_db)
    await _to_asesmen(async_client, test_db, headers, asesmen_prog, asesmen_slot, await _coach(test_db))  # asesmen

    keputusan_prog, keputusan_slot, _ = await _program(test_db)
    await _to_keputusan(
        async_client, test_db, headers, keputusan_prog, keputusan_slot, await _coach(test_db), [m]
    )  # keputusan

    await _registrant(
        test_db, prog.id, status="declined", decision_reason="Usia belum memenuhi",
        decided_at=service._now(),
    )  # selesai

    after = (await async_client.get(f"{API}/", headers=headers)).json()["data"]["counts"]
    assert after["baru"] - before["baru"] == 1
    assert after["jadwal"] - before["jadwal"] == 1
    assert after["asesmen"] - before["asesmen"] == 1
    assert after["keputusan"] - before["keputusan"] == 1
    assert after["selesai"] - before["selesai"] == 1
    assert after["semua"] - before["semua"] == 5
    assert after["semua"] == (
        after["baru"] + after["jadwal"] + after["asesmen"] + after["keputusan"] + after["selesai"]
    )


# ── Parent AthleteOut carries former_member for draft pre-fill ──────────────

@pytest.mark.asyncio
async def test_draft_returns_and_keeps_former_member_fields(async_client, test_db, actor):  # noqa: F811
    from unittest.mock import AsyncMock, patch

    from app.core.config import settings

    monkeypatch_open = settings.REGISTRATION_OPEN
    settings.REGISTRATION_OPEN = True
    try:
        prog, slot, venue = await _program(test_db)
        levels = await _levels(test_db)
        email = f"rev-{uuid.uuid4().hex[:10]}@example.com"
        with patch("app.api.v1.auth.email.send_verification_email", new=AsyncMock()):
            res = await async_client.post(
                "/api/v1/registration/account",
                json={
                    "kind": "parent", "name": "Orang Tua Uji TB", "email": email, "password": "Rahasia#2026",
                    "phone": "081234567890", "relation": "Ibu",
                },
            )
        assert res.status_code == 201, res.text
        headers = {
            "Authorization": f"Bearer {res.json()['data']['access_token']}",
            "X-CSRF-Token": res.cookies.get("csrf_token", ""),
        }

        body = {
            "name": "Anak Mantan Member", "birth_date": "2016-01-01", "sex": "L", "experience": "none",
            "gear": "advice", "emergency_same_as_account": True, "program_id": str(prog.id),
            "former_member": True, "former_level_id": str(levels["Swift"].id),
        }
        res = await async_client.post("/api/v1/registration/athletes", json=body, headers=headers)
        assert res.status_code == 201, res.text
        created = res.json()["data"]
        assert created["former_member"] is True
        assert created["former_level_id"] == str(levels["Swift"].id)
        assert created["former_level"] == {"id": str(levels["Swift"].id), "name": "Swift"}
        athlete_id = created["id"]

        res = await async_client.get("/api/v1/registration/me", headers=headers)
        mine = next(a for a in res.json()["data"]["athletes"] if a["id"] == athlete_id)
        assert mine["former_member"] is True
        assert mine["former_level_id"] == str(levels["Swift"].id)

        # update keeps them clear when former_member turns False
        body["former_member"] = False
        body["former_level_id"] = None
        res = await async_client.put(f"/api/v1/registration/athletes/{athlete_id}", json=body, headers=headers)
        assert res.status_code == 200, res.text
        assert res.json()["data"]["former_member"] is False
        assert res.json()["data"]["former_level_id"] is None
        assert res.json()["data"]["former_level"] is None
    finally:
        settings.REGISTRATION_OPEN = monkeypatch_open
