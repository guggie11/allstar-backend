"""RequestValidationError -> standard error envelope (issue #30).

Covers the amplop (envelope) shape the FE's `apiMessage` (error.message) and
error.details rely on, plus the Indonesian translations for the pydantic
error types we expect to actually hit in this API.
"""
import pytest


@pytest.mark.asyncio
async def test_missing_required_field_translates_to_wajib_diisi(async_client):
    res = await async_client.post(
        "/api/v1/auth/register", json={"email": "a@example.com", "password": "Str0ng@Pass1"}
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["message"] == "Wajib diisi."
    assert {"field": "name", "message": "Wajib diisi."} in body["error"]["details"]
    assert body["error"]["details"][0]["field"] != "body"
    assert "request_id" in body["error"]


@pytest.mark.asyncio
async def test_custom_validator_message_without_value_error_prefix(async_client):
    res = await async_client.post(
        "/api/v1/auth/register",
        json={"name": "Budi", "email": "budi@example.com", "password": "short"},
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    # The validator's own Indonesian message, no "Value error, " prefix.
    assert body["error"]["message"] == "Password minimal 8 karakter"
    assert body["error"]["details"] == [
        {"field": "password", "message": "Password minimal 8 karakter"}
    ]


@pytest.mark.asyncio
async def test_bare_assert_validator_message_without_assertion_failed_prefix():
    """`assertion_error` (bare `assert` inside a validator) strips pydantic's
    "Assertion failed, " prefix the same way `value_error` strips its own.
    The model lives in tests/_assertion_probe_model.py (not test_*.py) so
    pytest's assertion-rewrite hook doesn't instrument its bare `assert` —
    rewritten asserts add "where ..." introspection text pydantic doesn't
    produce, which would make this test lie about the real prefix."""
    from fastapi import FastAPI
    from fastapi.exceptions import RequestValidationError
    from httpx import ASGITransport, AsyncClient

    from app.core.exceptions import validation_exception_handler
    from tests._assertion_probe_model import AssertionProbeBody

    probe = FastAPI()
    probe.add_exception_handler(RequestValidationError, validation_exception_handler)

    @probe.post("/probe")
    async def _endpoint(body: AssertionProbeBody):
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=probe), base_url="http://test") as client:
        res = await client.post("/probe", json={"kode": "abc"})

    assert res.status_code == 422, res.text
    body = res.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["message"] == "Kode harus huruf besar"
    assert body["error"]["details"] == [
        {"field": "kode", "message": "Kode harus huruf besar"}
    ]


@pytest.mark.asyncio
async def test_malformed_uuid_path_param_translates_to_format_invalid(
    async_client, create_test_user, create_role, assign_role, auth_headers
):
    user = await create_test_user(email="val-uuid@example.com")
    role = await create_role("val-uuid-role", permissions=["training.update"])
    await assign_role(user, role)
    headers = auth_headers(user)
    headers["X-CSRF-Token"] = "t"
    async_client.cookies.set("csrf_token", "t")

    res = await async_client.patch(
        "/api/v1/training/tiers/not-a-uuid", json={"name": "X"}, headers=headers
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["message"] == "Format tidak valid."
    # loc is ("path", "row_id") -> "body" never appears, so the dotted path
    # keeps its "path." segment.
    assert body["error"]["details"] == [
        {"field": "path.row_id", "message": "Format tidak valid."}
    ]


@pytest.mark.asyncio
async def test_malformed_json_body_reports_field_body_not_char_index(async_client):
    """Invalid JSON syntax gives pydantic a loc of ("body", <char offset>);
    a raw character index is meaningless to a caller, so we report "body"
    instead (documented here, not the offset)."""
    res = await async_client.post(
        "/api/v1/auth/register",
        content=b"{bad json",
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["message"] == "Format tidak valid."
    assert body["error"]["details"] == [
        {"field": "body", "message": "Format tidak valid."}
    ]


@pytest.mark.asyncio
async def test_envelope_has_no_legacy_detail_key(async_client):
    res = await async_client.post("/api/v1/auth/register", json={})
    assert res.status_code == 422, res.text
    body = res.json()
    assert "detail" not in body
    assert set(body.keys()) == {"error"}
    assert set(body["error"].keys()) == {"code", "message", "details", "request_id"}
