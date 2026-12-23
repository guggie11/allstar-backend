"""Log aktivitas date_from/date_to filters interpret day bounds in WIB
(Asia/Jakarta), not UTC: a plain date for date_to must include everything up
to 23:59:59 WIB of that day, not stop at UTC midnight 7 hours earlier.
"""
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.api.v1.audit_logs.service import list_audit_logs
from app.models.audit import AuditLog

WIB = timezone(timedelta(hours=7))


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_wib_test_events(test_db):
    """Each test seeds module='wib-test' rows; the SQLite test DB is shared
    across tests in this module, so stale rows would inflate later counts."""
    yield
    await test_db.execute(delete(AuditLog).where(AuditLog.module == "wib-test"))
    await test_db.commit()


async def _seed_boundary_events(test_db):
    """One event just before WIB midnight (23:30 WIB on day 14), one just
    after (00:30 WIB on day 15). Both are stored as naive UTC."""
    before_midnight_wib = datetime(2026, 12, 14, 23, 30, 0, tzinfo=WIB)
    after_midnight_wib = datetime(2026, 12, 15, 0, 30, 0, tzinfo=WIB)
    test_db.add(AuditLog(
        action="create", module="wib-test", entity_id="before",
        created_at=before_midnight_wib.astimezone(UTC).replace(tzinfo=None),
    ))
    test_db.add(AuditLog(
        action="create", module="wib-test", entity_id="after",
        created_at=after_midnight_wib.astimezone(UTC).replace(tzinfo=None),
    ))
    await test_db.commit()


@pytest.mark.asyncio
async def test_bare_date_filters_use_wib_day_bounds(test_db):
    await _seed_boundary_events(test_db)

    # Day 14 (WIB) must hold only the 23:30 WIB event.
    rows, total = await list_audit_logs(
        test_db, module="wib-test",
        date_from=date(2026, 12, 14), date_to=date(2026, 12, 14),
    )
    assert total == 1 and rows[0]["entity_id"] == "before", rows

    # Day 15 (WIB) must hold only the 00:30 WIB event.
    rows, total = await list_audit_logs(
        test_db, module="wib-test",
        date_from=date(2026, 12, 15), date_to=date(2026, 12, 15),
    )
    assert total == 1 and rows[0]["entity_id"] == "after", rows

    # Both days together cover both events.
    rows, total = await list_audit_logs(
        test_db, module="wib-test",
        date_from=date(2026, 12, 14), date_to=date(2026, 12, 15),
    )
    assert total == 2, rows


@pytest.mark.asyncio
async def test_bare_date_to_is_inclusive_until_wib_end_of_day(test_db):
    """A naive 'date_to <= midnight UTC' bound would cut day 14 off at
    07:00 WIB, hiding the 23:30 WIB event -- the regression this fixes."""
    await _seed_boundary_events(test_db)

    rows, total = await list_audit_logs(
        test_db, module="wib-test", date_to=date(2026, 12, 14),
    )
    assert total == 1 and rows[0]["entity_id"] == "before", rows


@pytest.mark.asyncio
async def test_full_datetime_filters_still_work_as_exact_instants(test_db):
    """Backward compatible: a full (optionally zoned) datetime keeps behaving
    as an exact instant bound, not a WIB day bound."""
    await _seed_boundary_events(test_db)

    rows, total = await list_audit_logs(
        test_db, module="wib-test",
        date_from=datetime(2026, 12, 14, 23, 0, 0, tzinfo=WIB),
        date_to=datetime(2026, 12, 15, 0, 0, 0, tzinfo=WIB),
    )
    assert total == 1 and rows[0]["entity_id"] == "before", rows


@pytest.mark.asyncio
async def test_naive_datetime_without_a_zone_is_still_treated_as_utc(test_db):
    """Unchanged behaviour: a full datetime with no zone (e.g. what a client
    could send as `date_from=2026-12-14T00:00`) is NOT reinterpreted as WIB --
    only a bare `date` gets the WIB-day treatment. The naive value is taken
    as-is, matching the naive-UTC `created_at` column directly."""
    # UTC 2026-12-13 20:00 is WIB 2026-12-14 03:00 -- inside WIB day 14, but
    # before the naive UTC bound below, so it must be excluded.
    before_utc_bound = AuditLog(
        action="create", module="wib-test", entity_id="before-utc-bound",
        created_at=datetime(2026, 12, 13, 20, 0, 0),
    )
    # Exactly at the naive UTC bound: included (inclusive >=).
    at_utc_bound = AuditLog(
        action="create", module="wib-test", entity_id="at-utc-bound",
        created_at=datetime(2026, 12, 14, 0, 0, 0),
    )
    test_db.add_all([before_utc_bound, at_utc_bound])
    await test_db.commit()

    rows, total = await list_audit_logs(
        test_db, module="wib-test", date_from=datetime(2026, 12, 14, 0, 0),
    )
    assert total == 1 and rows[0]["entity_id"] == "at-utc-bound", rows


@pytest.mark.asyncio
async def test_bare_date_to_crosses_the_year_boundary_in_wib(test_db):
    """date_to=2026-12-31 (WIB) must still exclude 1 Jan 00:30 WIB, proving
    the 'next WIB day' rollover handles the year/month change correctly."""
    new_years_eve_wib = AuditLog(
        action="create", module="wib-test", entity_id="dec-31-wib",
        created_at=datetime(2026, 12, 31, 23, 30, 0, tzinfo=WIB)
        .astimezone(UTC).replace(tzinfo=None),
    )
    new_years_day_wib = AuditLog(
        action="create", module="wib-test", entity_id="jan-1-wib",
        created_at=datetime(2027, 1, 1, 0, 30, 0, tzinfo=WIB)
        .astimezone(UTC).replace(tzinfo=None),
    )
    test_db.add_all([new_years_eve_wib, new_years_day_wib])
    await test_db.commit()

    rows, total = await list_audit_logs(
        test_db, module="wib-test", date_to=date(2026, 12, 31),
    )
    assert total == 1 and rows[0]["entity_id"] == "dec-31-wib", rows


@pytest.mark.asyncio
async def test_endpoint_accepts_a_bare_date_query_param(
    async_client, test_db, create_test_user, create_role, assign_role, auth_headers,
):
    """The FE sends plain `YYYY-MM-DD` (input type=date); the router/query
    string path must resolve the same WIB day bounds as the service call."""
    await _seed_boundary_events(test_db)
    user = await create_test_user(email="wib-audit@example.com")
    role = await create_role("wib-audit-reader", permissions=["audit.read"])
    await assign_role(user, role)

    res = await async_client.get(
        "/api/v1/audit-logs/?module=wib-test&date_from=2026-12-14&date_to=2026-12-14",
        headers=auth_headers(user),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 1, body
    assert body["data"][0]["entity_id"] == "before", body
