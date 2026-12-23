"""Anggota (Kelas + Anggota Tahap 1, kontrak kelas-anggota.md).

The shared test_db is not rolled back between tests in this suite (several
other test files rely on the same pattern), so every level/program/athlete
here is made with a unique name — nothing is read back from global seed
data that another test could have polluted.
"""
import uuid
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import delete, select

from app.core.training_seed import seed_training
from app.models.coach import CoachProfile
from app.models.registration import Athlete, AthleteMemberEvent, RegistrantProfile
from app.models.training import ClassLevel, ClassLevelCoach, Program, TrainingTier
from app.models.user import User

API = "/api/v1/members"
PASSWORD = "Str0ng@Pass1"


def _name(prefix="X"):
    return f"{prefix} {uuid.uuid4().hex[:8]}"


async def _actor(async_client, test_db, create_test_user, create_role, assign_role, perms=("members.read", "members.update")):
    role = await create_role(f"mt-{uuid.uuid4().hex[:8]}", permissions=list(perms))
    email = f"mt-{uuid.uuid4().hex[:8]}@example.com"
    user = await create_test_user(email=email, password=PASSWORD)
    await assign_role(user, role)
    res = await async_client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    headers = {
        "Authorization": f"Bearer {res.json()['data']['access_token']}",
        "X-CSRF-Token": res.cookies.get("csrf_token", ""),
    }
    return headers, user


@pytest.fixture
def actor(async_client, test_db, create_test_user, create_role, assign_role):
    async def _make(perms=("members.read", "members.update")):
        return await _actor(async_client, test_db, create_test_user, create_role, assign_role, perms)
    return _make


@pytest.fixture(autouse=True)
async def _cleanup(test_db):
    """Every level/program/athlete/coach this file makes is named with a
    distinctive prefix (Lvl/Prog, membcoach-/membparent- emails); delete them
    after each test so later test files' exact-count assertions over the
    shared, never-rolled-back test_db are not polluted."""
    yield
    await test_db.rollback()
    level_ids = [
        r for r, in (await test_db.execute(select(ClassLevel.id).where(ClassLevel.name.like("Lvl %"))))
    ]
    program_ids = [
        r for r, in (await test_db.execute(select(Program.id).where(Program.name.like("Prog %"))))
    ]
    athlete_ids = [
        r for r, in (
            await test_db.execute(
                select(Athlete.id).where(Athlete.level_id.in_(level_ids) | Athlete.program_id.in_(program_ids))
            )
        )
    ]
    coach_user_ids = [
        r for r, in (await test_db.execute(select(User.id).where(User.email.like("membcoach-%"))))
    ]
    parent_user_ids = [
        r for r, in (await test_db.execute(select(User.id).where(User.email.like("membparent-%"))))
    ]
    from app.models.audit import AuditLog

    await test_db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(a) for a in athlete_ids])))
    await test_db.execute(delete(Athlete).where(Athlete.id.in_(athlete_ids)))
    await test_db.execute(delete(RegistrantProfile).where(RegistrantProfile.user_id.in_(parent_user_ids)))
    await test_db.execute(delete(CoachProfile).where(CoachProfile.user_id.in_(coach_user_ids)))
    await test_db.execute(delete(ClassLevel).where(ClassLevel.id.in_(level_ids)))
    await test_db.execute(delete(Program).where(Program.id.in_(program_ids)))
    await test_db.execute(delete(User).where(User.id.in_(coach_user_ids + parent_user_ids)))
    await test_db.commit()


async def _tier(test_db) -> TrainingTier:
    await seed_training(test_db)
    return (await test_db.execute(select(TrainingTier).limit(1))).scalars().one()


async def _level(test_db, *, capacity=None, name=None) -> ClassLevel:
    tier = await _tier(test_db)
    lv = ClassLevel(id=uuid.uuid4(), name=name or _name("Lvl"), tier_id=tier.id, capacity=capacity, order_index=0)
    test_db.add(lv)
    await test_db.commit()
    await test_db.refresh(lv)
    return lv


async def _program(test_db, *, name=None) -> Program:
    p = Program(id=uuid.uuid4(), name=name or _name("Prog"), kind="regular", order_index=0)
    test_db.add(p)
    await test_db.commit()
    await test_db.refresh(p)
    return p


async def _coach_profile(test_db, *, name="Coach Uji") -> CoachProfile:
    user = User(
        id=uuid.uuid4(), name=name, email=f"membcoach-{uuid.uuid4().hex[:8]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    test_db.add(user)
    await test_db.flush()
    profile = CoachProfile(id=uuid.uuid4(), user_id=user.id, position="coach", status="active")
    test_db.add(profile)
    await test_db.commit()
    return profile


async def _parent(test_db, name="Ortu Uji") -> User:
    user = User(
        id=uuid.uuid4(), name=name, email=f"membparent-{uuid.uuid4().hex[:8]}@example.com",
        status="active", is_verified=True, password_hash=None,
    )
    test_db.add(user)
    await test_db.flush()
    test_db.add(RegistrantProfile(user_id=user.id, kind="parent", phone="0812", relation="Ayah"))
    await test_db.commit()
    return user


async def _member(test_db, *, level, program, status="active", name=None) -> Athlete:
    parent = await _parent(test_db)
    a = Athlete(
        id=uuid.uuid4(), account_id=parent.id, is_self=False, name=name or _name("Anak"),
        birth_date=date(2015, 1, 1), sex="L", experience="none", gear="complete",
        program_id=program.id, status=status, level_id=level.id if level else None,
        decided_at=None,
    )
    test_db.add(a)
    await test_db.commit()
    await test_db.refresh(a)
    return a


# ── Permissions ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_parent_and_coach_without_permission_get_403(async_client, test_db, create_test_user, auth_headers):
    user = await create_test_user(email=f"nop-{uuid.uuid4().hex[:8]}@example.com")
    headers = auth_headers(user)
    assert (await async_client.get(API, headers=headers)).status_code == 403
    assert (await async_client.get(f"{API}/summary", headers=headers)).status_code == 403


@pytest.mark.asyncio
async def test_read_only_role_cannot_mutate(async_client, test_db, actor):
    headers, _ = await actor(perms=("members.read",))
    level, program = await _level(test_db), await _program(test_db)
    m = await _member(test_db, level=level, program=program)
    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "cuti", "reason": "x"}, headers=headers
    )
    assert res.status_code == 403


# ── member_count excludes cuti/nonaktif ──────────────────────────────────────


@pytest.mark.asyncio
async def test_member_count_excludes_cuti_and_nonaktif(async_client, test_db, actor):
    from app.api.v1.training import service as training_service

    headers, _ = await actor()
    level, program = await _level(test_db), await _program(test_db)
    await _member(test_db, level=level, program=program, status="active")
    await _member(test_db, level=level, program=program, status="cuti")
    await _member(test_db, level=level, program=program, status="nonaktif")

    counts = await training_service.member_counts(test_db, [level.id])
    assert counts.get(level.id, 0) == 1

    res = await async_client.get(f"{API}/summary", headers=headers)
    data = res.json()["data"]
    lv = next(lv for lv in data["per_level"] if lv["id"] == str(level.id))
    assert lv["member_count"] == 1


@pytest.mark.asyncio
async def test_sabotage_member_count_would_count_cuti(test_db):
    """Sabotage check: member_count must filter status == 'active', not just != 'nonaktif'."""
    from app.api.v1.training import service as training_service

    level, program = await _level(test_db), await _program(test_db)
    await _member(test_db, level=level, program=program, status="active")
    await _member(test_db, level=level, program=program, status="cuti")
    counts = await training_service.member_counts(test_db, [level.id])
    assert counts.get(level.id, 0) == 1, "cuti must not be counted in member_count"


# ── Status machine ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_status_transitions_and_reason_required(async_client, test_db, actor):
    headers, _ = await actor()
    level, program = await _level(test_db), await _program(test_db)
    m = await _member(test_db, level=level, program=program)

    res = await async_client.post(f"{API}/{m.id}/status", json={"status": "cuti"}, headers=headers)
    assert res.status_code == 422, res.text

    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "cuti", "reason": "Cedera lutut"}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "cuti"

    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "cuti", "reason": "lagi"}, headers=headers
    )
    assert res.status_code == 409

    res = await async_client.post(f"{API}/{m.id}/status", json={"status": "active"}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "active"

    events = (
        await test_db.execute(
            select(AthleteMemberEvent).where(AthleteMemberEvent.athlete_id == m.id).order_by(AthleteMemberEvent.at)
        )
    ).scalars().all()
    assert [e.kind for e in events] == ["status", "status"]
    assert events[0].reason == "Cedera lutut" and events[0].to_value == "cuti"
    assert events[1].to_value == "active"


@pytest.mark.asyncio
async def test_nonaktif_requires_reason_and_history_shown(async_client, test_db, actor):
    headers, _ = await actor()
    level, program = await _level(test_db), await _program(test_db)
    m = await _member(test_db, level=level, program=program)

    res = await async_client.post(f"{API}/{m.id}/status", json={"status": "nonaktif"}, headers=headers)
    assert res.status_code == 422

    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "nonaktif", "reason": "Pindah kota"}, headers=headers
    )
    assert res.status_code == 200, res.text

    detail = (await async_client.get(f"{API}/{m.id}", headers=headers)).json()["data"]
    assert detail["status"] == "nonaktif"
    assert detail["nonaktif_reason"] == "Pindah kota"
    assert len(detail["history"]) == 1
    assert detail["history"][0]["reason"] == "Pindah kota"


@pytest.mark.asyncio
async def test_reactivate_into_a_full_level_is_blocked(async_client, test_db, actor):
    """Owner decision: cuti frees the seat (member_count excludes it); the
    seat can fill up while they're away, so reactivating back into their
    own (now full) level must be blocked just like move()."""
    headers, _ = await actor()
    program = await _program(test_db)
    full_level = await _level(test_db, capacity=1)
    m = await _member(test_db, level=full_level, program=program, status="active")

    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "cuti", "reason": "Cedera"}, headers=headers
    )
    assert res.status_code == 200, res.text

    # Someone else takes the now-free seat while m is on cuti.
    await _member(test_db, level=full_level, program=program, status="active")

    res = await async_client.post(f"{API}/{m.id}/status", json={"status": "active"}, headers=headers)
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "LEVEL_FULL"
    assert "Pindahkan ke level lain dulu" in res.json()["error"]["message"]

    await test_db.refresh(m)
    assert m.status == "cuti"  # the failed reactivation must not have changed anything


@pytest.mark.asyncio
async def test_move_a_cuti_child_then_reactivate_into_the_new_level(async_client, test_db, actor):
    """Admin's way out of test_reactivate_into_a_full_level_is_blocked:
    move the cuti/nonaktif child to a level with room, then reactivate."""
    headers, _ = await actor()
    program = await _program(test_db)
    full_level = await _level(test_db, capacity=1)
    open_level = await _level(test_db)
    m = await _member(test_db, level=full_level, program=program, status="active")

    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "cuti", "reason": "Cedera"}, headers=headers
    )
    assert res.status_code == 200, res.text
    await _member(test_db, level=full_level, program=program, status="active")  # fills the seat

    # Moving is allowed even while on cuti.
    res = await async_client.patch(
        f"{API}/{m.id}/move", json={"level_id": str(open_level.id), "reason": "pindah saat cuti"}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["level"]["id"] == str(open_level.id)

    res = await async_client.post(f"{API}/{m.id}/status", json={"status": "active"}, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "active"
    assert res.json()["data"]["level"]["id"] == str(open_level.id)


# ── Level move: capacity + coach-in-level ────────────────────────────────────


@pytest.mark.asyncio
async def test_level_move_blocks_when_full(async_client, test_db, actor):
    headers, _ = await actor()
    program = await _program(test_db)
    small = await _level(test_db, capacity=1)
    other = await _level(test_db)
    await _member(test_db, level=small, program=program, status="active")
    moving = await _member(test_db, level=other, program=program, status="active")

    res = await async_client.patch(
        f"{API}/{moving.id}/move",
        json={"level_id": str(small.id), "reason": "hasil asesmen ulang"},
        headers=headers,
    )
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "LEVEL_FULL"


@pytest.mark.asyncio
async def test_level_move_requires_reason(async_client, test_db, actor):
    headers, _ = await actor()
    program = await _program(test_db)
    level, other = await _level(test_db), await _level(test_db)
    m = await _member(test_db, level=level, program=program)
    res = await async_client.patch(f"{API}/{m.id}/move", json={"level_id": str(other.id)}, headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_coach_must_belong_to_target_level(async_client, test_db, actor):
    headers, _ = await actor()
    level, program = await _level(test_db), await _program(test_db)
    m = await _member(test_db, level=level, program=program)
    outsider = await _coach_profile(test_db, name="Coach Lain")

    res = await async_client.patch(
        f"{API}/{m.id}/move", json={"coach_profile_id": str(outsider.id)}, headers=headers
    )
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "COACH_NOT_IN_LEVEL"

    test_db.add(ClassLevelCoach(class_level_id=level.id, coach_profile_id=outsider.id, position=1))
    await test_db.commit()
    res = await async_client.patch(
        f"{API}/{m.id}/move", json={"coach_profile_id": str(outsider.id)}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["coach"]["id"] == str(outsider.id)


@pytest.mark.asyncio
async def test_sabotage_coach_in_level_check_is_not_skippable(async_client, test_db, actor):
    """Sabotage check: a coach from a different level must be rejected, not silently accepted."""
    headers, _ = await actor()
    program = await _program(test_db)
    level, other_level = await _level(test_db), await _level(test_db)
    m = await _member(test_db, level=level, program=program)
    other_level_coach = await _coach_profile(test_db, name="Coach Lain Level")
    test_db.add(ClassLevelCoach(class_level_id=other_level.id, coach_profile_id=other_level_coach.id, position=1))
    await test_db.commit()

    res = await async_client.patch(
        f"{API}/{m.id}/move", json={"coach_profile_id": str(other_level_coach.id)}, headers=headers
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "COACH_NOT_IN_LEVEL"


@pytest.mark.asyncio
async def test_level_change_clears_coach(async_client, test_db, actor):
    headers, _ = await actor()
    program = await _program(test_db)
    level, other = await _level(test_db), await _level(test_db)
    coach = await _coach_profile(test_db)
    test_db.add(ClassLevelCoach(class_level_id=level.id, coach_profile_id=coach.id, position=1))
    await test_db.commit()
    m = await _member(test_db, level=level, program=program)
    m.coach_profile_id = coach.id
    await test_db.commit()

    res = await async_client.patch(
        f"{API}/{m.id}/move", json={"level_id": str(other.id), "reason": "naik level"}, headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["coach"] is None


# ── Filters / search ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_filters_and_search(async_client, test_db, actor):
    headers, _ = await actor()
    program = await _program(test_db)
    swift, sirius = await _level(test_db), await _level(test_db)
    unique = _name("Findme")
    await _member(test_db, level=swift, program=program, status="active", name=unique)
    await _member(test_db, level=sirius, program=program, status="active", name=_name("Lainnya"))
    await _member(test_db, level=swift, program=program, status="cuti", name=_name("Cuti"))

    res = await async_client.get(f"{API}?level_id={swift.id}&status=active&search={unique[:6]}", headers=headers)
    data = res.json()["data"]
    assert data["total"] == 1 and data["items"][0]["name"] == unique

    res = await async_client.get(f"{API}?search={unique[:6]}", headers=headers)
    data = res.json()["data"]
    assert data["total"] == 1 and data["items"][0]["name"] == unique


# ── N+1 regression (issue 2) ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_members_does_not_n_plus_1_on_parent_lookup(test_db, actor):
    """list_members must batch the parent name/phone lookup: the SQL
    statement count for a page must not grow with the number of items."""
    from sqlalchemy import event

    from app.api.v1.members import service as members_service
    from tests.conftest import test_engine

    headers, _ = await actor()
    level, program = await _level(test_db), await _program(test_db)
    for _ in range(20):
        await _member(test_db, level=level, program=program, status="active")

    counts = {}
    for n in (5, 20):
        statements = []

        def _count(conn, cursor, statement, parameters, context, executemany, _acc=statements):
            _acc.append(statement)

        event.listen(test_engine.sync_engine, "before_cursor_execute", _count)
        try:
            await members_service.list_members(
                test_db, status="active", level_id=level.id, program_id=None, coach_id=None,
                search=None, issue=None, sort="name", page=1, page_size=n,
            )
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", _count)
        counts[n] = len(statements)

    assert counts[5] == counts[20], f"query count grew with page size: {counts}"


# ── "Perlu tindakan" server-side filter (issue 5) ────────────────────────────


@pytest.mark.asyncio
async def test_issue_filter_matches_summary_issue_counts(async_client, test_db, actor):
    headers, _ = await actor()
    program = await _program(test_db)
    other_level = await _level(test_db)
    no_level_member = await _member(test_db, level=None, program=program, status="active")
    cuti_member = await _member(test_db, level=other_level, program=program, status="cuti")

    res = await async_client.get(f"{API}?issue=no_level", headers=headers)
    data = res.json()["data"]
    assert data["total"] == 1 and data["items"][0]["id"] == str(no_level_member.id)

    res = await async_client.get(f"{API}?issue=cuti", headers=headers)
    data = res.json()["data"]
    assert data["total"] == 1 and data["items"][0]["id"] == str(cuti_member.id)

    res = await async_client.get(f"{API}?issue=ngaco", headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_issue_any_is_the_union_of_the_four_kinds(async_client, test_db, actor):
    """issue=no_program is included in the union for completeness, but
    athletes.program_id is NOT NULL (every athlete has a program from
    registration on), so it can never actually contribute a row — there is
    no way to construct that case against the real schema."""
    headers, _ = await actor()
    program = await _program(test_db)
    full_level = await _level(test_db, capacity=1)
    other_level = await _level(test_db)

    no_level_member = await _member(test_db, level=None, program=program, status="active")
    cuti_member = await _member(test_db, level=other_level, program=program, status="cuti")
    over_capacity_member_1 = await _member(test_db, level=full_level, program=program, status="active")
    over_capacity_member_2 = await _member(test_db, level=full_level, program=program, status="active")
    # Fine, not in any issue — must not show up under "any".
    await _member(test_db, level=other_level, program=program, status="active")

    expected_ids = {
        str(no_level_member.id), str(cuti_member.id),
        str(over_capacity_member_1.id), str(over_capacity_member_2.id),
    }

    res = await async_client.get(f"{API}?issue=any&page_size=100", headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["total"] == len(expected_ids)
    assert {i["id"] for i in data["items"]} == expected_ids

    res = await async_client.get(f"{API}?issue=ngaco", headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_over_capacity_issue_counts_levels_in_summary_members_in_list(async_client, test_db, actor):
    """Reviewer follow-up 1: summary's over_capacity counts LEVELS (how
    many are over), issue=over_capacity lists every MEMBER of those levels
    — a level 1-over-capacity with 3 members gives summary count=1 but
    list total=3."""
    headers, _ = await actor()
    program = await _program(test_db)
    full_level = await _level(test_db, capacity=2)
    for _ in range(3):
        await _member(test_db, level=full_level, program=program, status="active")

    res = await async_client.get(f"{API}/summary", headers=headers)
    data = res.json()["data"]
    lv = next(lv for lv in data["per_level"] if lv["id"] == str(full_level.id))
    assert lv["member_count"] == 3 and lv["capacity"] == 2
    issue = next(i for i in data["issues"] if i["kind"] == "over_capacity")
    assert issue["count"] == 1
    assert issue["label"] == "1 level melebihi kapasitas"

    res = await async_client.get(f"{API}?issue=over_capacity", headers=headers)
    data = res.json()["data"]
    assert data["total"] == 3
    assert all(i["level"]["id"] == str(full_level.id) for i in data["items"])


@pytest.mark.asyncio
async def test_a_level_exactly_at_capacity_is_not_over_capacity(async_client, test_db, actor):
    """Bug fix: >= flagged a level exactly full (2/2) as over capacity;
    must be strictly > to count as 'melebihi kapasitas'."""
    headers, _ = await actor()
    program = await _program(test_db)
    exact_level = await _level(test_db, capacity=2)
    over_level = await _level(test_db, capacity=2)
    for _ in range(2):
        await _member(test_db, level=exact_level, program=program, status="active")
    for _ in range(3):
        await _member(test_db, level=over_level, program=program, status="active")

    res = await async_client.get(f"{API}/summary", headers=headers)
    data = res.json()["data"]
    issue = next(i for i in data["issues"] if i["kind"] == "over_capacity")
    assert issue["count"] == 1  # only over_level, not exact_level
    assert data["needs_action_members"] == 3  # only over_level's 3 members

    res = await async_client.get(f"{API}?issue=over_capacity", headers=headers)
    data = res.json()["data"]
    assert data["total"] == 3
    assert all(i["level"]["id"] == str(over_level.id) for i in data["items"])

    res = await async_client.get(f"{API}?issue=any", headers=headers)
    assert all(i["level"]["id"] != str(exact_level.id) for i in res.json()["data"]["items"])


@pytest.mark.asyncio
async def test_status_audit_always_has_reason_length_never_raw_reason_key(async_client, test_db, actor):
    """Bug fix: activating (no reason) used to store "reason": null while
    cuti/nonaktif (with a reason) stored "reason_length" — must always be
    reason_length, never a "reason" key, in either direction."""
    from app.models.audit import AuditLog

    headers, _ = await actor()
    level, program = await _level(test_db), await _program(test_db)
    m = await _member(test_db, level=level, program=program, status="active")

    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "cuti", "reason": "Cedera lutut"}, headers=headers
    )
    assert res.status_code == 200, res.text
    res = await async_client.post(f"{API}/{m.id}/status", json={"status": "active"}, headers=headers)
    assert res.status_code == 200, res.text

    logs = (
        await test_db.execute(
            select(AuditLog)
            .where(AuditLog.entity_id == str(m.id), AuditLog.action == "status")
            .order_by(AuditLog.created_at)
        )
    ).scalars().all()
    assert len(logs) == 2
    cuti_log, activate_log = logs
    assert "reason" not in cuti_log.new_value
    assert cuti_log.new_value["reason_length"] == len("Cedera lutut")
    assert "reason" not in activate_log.new_value
    assert activate_log.new_value["reason_length"] is None


# ── Bulk move ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bulk_move_program(async_client, test_db, actor):
    headers, _ = await actor()
    level = await _level(test_db)
    program, target = await _program(test_db), await _program(test_db)
    a = await _member(test_db, level=level, program=program)
    b = await _member(test_db, level=level, program=program)

    res = await async_client.post(
        f"{API}/bulk-move", json={"athlete_ids": [str(a.id), str(b.id)], "program_id": str(target.id)},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["moved"] == 2
    await test_db.refresh(a)
    await test_db.refresh(b)
    assert a.program_id == target.id and b.program_id == target.id


# ── Audit content ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_audit_never_stores_reason_text(async_client, test_db, actor):
    from app.models.audit import AuditLog

    headers, _ = await actor()
    level, program = await _level(test_db), await _program(test_db)
    m = await _member(test_db, level=level, program=program)
    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "nonaktif", "reason": "Rahasia pribadi 12345"}, headers=headers
    )
    assert res.status_code == 200, res.text

    log = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.entity_id == str(m.id)).order_by(AuditLog.created_at.desc())
        )
    ).scalars().first()
    assert log is not None
    blob = str(log.new_value)
    assert "Rahasia pribadi 12345" not in blob
    assert log.new_value.get("reason_length") == len("Rahasia pribadi 12345")


# ── Owner integration-test fixes (A/B/C) ─────────────────────────────────────


@pytest.mark.asyncio
async def test_history_shows_human_labels_not_raw_uuids(async_client, test_db, actor):
    """Fix A: history items carry from_label/to_label alongside the raw ids."""
    headers, _ = await actor()
    level, other_level = await _level(test_db), await _level(test_db)
    program, other_program = await _program(test_db), await _program(test_db)
    coach = await _coach_profile(test_db, name="Coach Label")
    test_db.add(ClassLevelCoach(class_level_id=other_level.id, coach_profile_id=coach.id, position=1))
    await test_db.commit()
    m = await _member(test_db, level=level, program=program)

    res = await async_client.patch(
        f"{API}/{m.id}/move",
        json={
            "level_id": str(other_level.id), "program_id": str(other_program.id),
            "coach_profile_id": str(coach.id), "reason": "tes label riwayat",
        },
        headers=headers,
    )
    assert res.status_code == 200, res.text

    res = await async_client.post(
        f"{API}/{m.id}/status", json={"status": "cuti", "reason": "tes label status"}, headers=headers
    )
    assert res.status_code == 200, res.text

    history = (await async_client.get(f"{API}/{m.id}", headers=headers)).json()["data"]["history"]
    by_kind = {e["kind"]: e for e in history}

    assert by_kind["level"]["from_label"] == level.name
    assert by_kind["level"]["to_label"] == other_level.name
    assert by_kind["program"]["from_label"] == program.name
    assert by_kind["program"]["to_label"] == other_program.name
    assert by_kind["coach"]["from_label"] is None  # no coach before
    assert by_kind["coach"]["to_label"] == "Coach Label"
    assert by_kind["status"]["from_label"] == "Aktif"
    assert by_kind["status"]["to_label"] == "Cuti"
    # Raw values are still there too.
    assert by_kind["level"]["to_value"] == str(other_level.id)


@pytest.mark.asyncio
async def test_history_labels_are_batched_not_n_plus_1(test_db):
    """Fix A: label lookup is one query per kind (level/program/coach),
    not one per event — SQL statement count must not grow with history size."""
    from sqlalchemy import event

    from app.api.v1.members import service as members_service
    from tests.conftest import test_engine

    level_a, level_b, level_c = await _level(test_db), await _level(test_db), await _level(test_db)
    program = await _program(test_db)
    m = await _member(test_db, level=level_a, program=program)

    for target in (level_b, level_c, level_a, level_b):
        test_db.add(AthleteMemberEvent(
            id=uuid.uuid4(), athlete_id=m.id, kind="level", from_value=str(level_a.id),
            to_value=str(target.id), reason=None, by_user_id=None, at=datetime.now(UTC).replace(tzinfo=None),
        ))
    await test_db.commit()

    statements = []

    def _count(conn, cursor, statement, parameters, context, executemany, _acc=statements):
        _acc.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", _count)
    try:
        await members_service._events_out(test_db, m.id)
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", _count)

    # 1 to fetch events + 1 to look up level names, regardless of how many
    # level events there are.
    assert len(statements) <= 2, f"expected a flat, batched query count, got {len(statements)}"


@pytest.mark.asyncio
async def test_move_and_bulk_move_are_audited(async_client, test_db, actor):
    """Fix B: level/program/coach moves reach audit_logs, not just status
    (the bug was old_value holding raw uuid.UUID objects, which made the
    audit INSERT fail and get silently swallowed by audit_after_commit)."""
    from app.models.audit import AuditLog

    headers, _ = await actor()
    level, other_level = await _level(test_db), await _level(test_db)
    program, other_program = await _program(test_db), await _program(test_db)
    m = await _member(test_db, level=level, program=program)
    a = await _member(test_db, level=level, program=program)
    b = await _member(test_db, level=level, program=program)

    res = await async_client.patch(
        f"{API}/{m.id}/move",
        json={"level_id": str(other_level.id), "reason": "tes audit pindah"},
        headers=headers,
    )
    assert res.status_code == 200, res.text

    move_logs = (
        await test_db.execute(
            select(AuditLog).where(AuditLog.entity_id == str(m.id), AuditLog.action == "move")
        )
    ).scalars().all()
    assert len(move_logs) == 1, "move must be audited"
    assert move_logs[0].new_value.get("level_id") == str(other_level.id)
    assert "reason" not in move_logs[0].new_value
    assert move_logs[0].new_value.get("reason_length") == len("tes audit pindah")

    res = await async_client.post(
        f"{API}/bulk-move",
        json={"athlete_ids": [str(a.id), str(b.id)], "program_id": str(other_program.id)},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    bulk_logs = (
        await test_db.execute(select(AuditLog).where(AuditLog.action == "bulk-move"))
    ).scalars().all()
    assert len(bulk_logs) >= 1, "bulk-move must be audited"


@pytest.mark.asyncio
async def test_needs_action_members_is_distinct_member_count(async_client, test_db, actor):
    """Fix C: needs_action_members is the KPI — distinct members matched by
    issue=any, not a sum of the per-issue counts (which double counts and
    mixes levels with members)."""
    headers, _ = await actor()
    program = await _program(test_db)
    full_level = await _level(test_db, capacity=1)
    await _member(test_db, level=None, program=program, status="active")
    await _member(test_db, level=full_level, program=program, status="active")
    await _member(test_db, level=full_level, program=program, status="active")

    res = await async_client.get(f"{API}/summary", headers=headers)
    data = res.json()["data"]
    assert data["needs_action_members"] == 3

    res = await async_client.get(f"{API}?issue=any&page_size=100", headers=headers)
    assert res.json()["data"]["total"] == 3
