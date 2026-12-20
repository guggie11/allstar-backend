"""Points in time leave the API as UTC with a "Z".

The database keeps naive UTC. Sent without a zone, a browser reads
"2026-12-20T06:42:42" as local time, so Log aktivitas, sessions and
notifications showed times 7 hours early in WIB.
"""
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import BaseModel

from app.schemas.common import UTCDateTime


class _Out(BaseModel):
    at: UTCDateTime
    maybe: UTCDateTime | None = None


def test_naive_values_are_read_as_utc():
    out = _Out(at=datetime(2026, 12, 20, 6, 42, 42)).model_dump(mode="json")
    assert out == {"at": "2026-12-20T06:42:42Z", "maybe": None}


def test_aware_values_are_converted_to_utc():
    wib = timezone(timedelta(hours=7))
    out = _Out(at=datetime(2026, 12, 20, 13, 42, 42, tzinfo=wib)).model_dump(mode="json")
    assert out["at"] == "2026-12-20T06:42:42Z"


def test_python_mode_keeps_the_datetime():
    """Only the JSON form changes; code that dumps to Python still gets a datetime."""
    at = datetime(2026, 12, 20, 6, 42, 42)
    assert _Out(at=at).model_dump()["at"] == at


@pytest.mark.asyncio
async def test_api_responses_carry_the_zone(async_client, create_test_user, auth_headers):
    user = await create_test_user(email="utc@example.com")
    res = await async_client.get("/api/v1/auth/me", headers=auth_headers(user))
    assert res.status_code == 200, res.text
    created = res.json()["data"]["created_at"]
    assert created.endswith("Z"), created
    sent = datetime.fromisoformat(created)
    assert abs(sent - datetime.now(UTC)) < timedelta(minutes=5)
