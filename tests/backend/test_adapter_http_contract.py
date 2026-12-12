import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_backend.models import Identity
from agent_backend.protocol import Resources

pytestmark = pytest.mark.protocol

MODEL = {
    "provider": "openai-compatible",
    "baseURL": "https://example.test/v1",
    "apiKey": "contract-secret-never-public",
    "model": "test-model",
}


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/v1/health"),
        ("GET", "/v1/capabilities"),
        ("GET", "/v1/status"),
        ("GET", "/v1/sessions/s"),
        ("PUT", "/v1/sessions/s"),
        ("POST", "/v1/sessions/s/export"),
        ("POST", "/v1/sessions/s/import"),
        ("POST", "/v1/sessions/s/verify"),
        ("POST", "/v1/sessions/s/delete"),
        ("PUT", "/v1/requests/r"),
        ("GET", "/v1/requests/r"),
        ("POST", "/v1/requests/r/cancel"),
        ("GET", "/v1/requests/r/events"),
        ("GET", "/v1/requests/r/events/stream"),
        ("PUT", "/v1/configuration"),
        ("POST", "/v1/requests/r/artifacts/a"),
    ],
)
async def test_all_protocol_routes_authenticate_before_validation(adapter, method, path):
    for token in ("", "Bearer wrong", "Basic test-token"):
        response = await adapter.http.request(method, path, headers={"Authorization": token})
        assert response.status_code == 401
        assert response.json()["error"] == {
            "code": "UNAUTHORIZED",
            "message": "invalid bucket token",
            "retryable": False,
        }


@pytest.mark.parametrize("change", ["frontend", "identity", "chat", "workspace", "individual"])
async def test_session_scope_rejected_before_driver_is_called(adapter, monkeypatch, change):
    h = adapter
    spec = h.spec().model_dump()
    if change == "frontend":
        spec["owner"]["frontend_id"] = "other"
    elif change == "identity":
        spec["owner"]["identity_id"] = "forged"
    elif change == "chat":
        spec["owner"]["chat_id"] = ""
    elif change == "workspace":
        spec["workspace"] = str(h.config.workspace_root / "web/bob")
    else:
        h.config.owner = Identity(frontend_id="web", user_id="bob")
    driver = AsyncMock(side_effect=AssertionError("must reject before backend call"))
    monkeypatch.setattr(h.driver, "ensure_session", driver)
    response = await h.http.put("/v1/sessions/s", json=spec)
    assert response.status_code == 403
    driver.assert_not_awaited()


@pytest.mark.parametrize("path", ["", "/events", "/events/stream", "/cancel"])
async def test_missing_request_has_structured_error(adapter, path):
    response = (
        await adapter.http.post("/v1/requests/missing/cancel", json={})
        if path == "/cancel"
        else await adapter.http.get("/v1/requests/missing" + path)
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "REQUEST_NOT_FOUND"


@pytest.mark.parametrize("cursor", ["-1", "abc"])
@pytest.mark.parametrize("stream", [False, True])
async def test_invalid_replay_cursor_is_rejected(adapter, cursor, stream):
    await adapter.enqueue()
    response = await adapter.http.get(
        "/v1/requests/r/events" + ("/stream" if stream else ""),
        **({"headers": {"Last-Event-ID": cursor}} if stream else {"params": {"after": cursor}}),
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


async def test_health_unready_and_transport_errors_are_sanitized(adapter, monkeypatch):
    adapter.driver.available = False
    response = await adapter.http.get("/v1/health")
    assert response.status_code == 503 and response.json()["ready"] is False
    for code, expected in ((404, 404), (409, 409), (401, 503), (500, 503)):
        error = httpx.HTTPStatusError(
            "secret-backend-url",
            request=httpx.Request("GET", "http://private"),
            response=httpx.Response(code),
        )
        monkeypatch.setattr(adapter.driver, "session", AsyncMock(side_effect=error))
        response = await adapter.http.get("/v1/sessions/s")
        assert response.status_code == expected and "secret-backend-url" not in response.text
        assert response.json()["error"]["retryable"] is (expected == 503)


async def test_model_override_is_encrypted_conflict_checked_and_never_public(adapter):
    h = adapter
    value = await h.enqueue("base")
    value["request_id"] = "secret"
    await h.submit(value, MODEL)
    row = h.service.record("secret")
    assert (
        h.service.models.load(row["submit"]["model_config_ref"]).wire()["apiKey"] == MODEL["apiKey"]
    )
    await h.service.poll("secret")
    h.answer("secret")
    await h.service.poll("secret")
    for response in (
        await h.request("secret"),
        await h.events("secret"),
        h.service.db.records("request"),
    ):
        assert MODEL["apiKey"] not in json.dumps(response)
    for path in h.service.models.directory.iterdir():
        assert MODEL["apiKey"].encode() not in path.read_bytes()
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await h.submit(value, {**MODEL, "apiKey": "changed"})
    assert exc.value.response.status_code == 409
    response = await h.http.put(
        "/v1/requests/invalid",
        json={"submit": value, "model_config": {**MODEL, "provider": "unsupported"}},
    )
    assert response.status_code == 400 and MODEL["apiKey"] not in response.text


async def test_foreign_secret_reference_is_not_forwarded(adapter):
    await adapter.enqueue(model_config_ref="f" * 64)
    assert "model_config_ref" not in adapter.service.record("r")["submit"]


async def test_resource_override_persists_and_takes_precedence_over_file(adapter):
    h = adapter
    path = h.config.adapter.resources_file
    path.write_text('{"skills":["file-skills"]}', encoding="utf-8")
    assert (await h.service.desired_resources()).skills == ["file-skills"]
    resources = {
        "skills": [],
        "mcp_servers": {"local": {"transport": "stdio", "command": ["tool"]}},
    }
    assert (await h.configure(resources))["applied"] is True
    path.write_text("invalid JSON now ignored", encoding="utf-8")
    assert await h.service.desired_resources() == Resources.model_validate(resources)
    assert h.driver.resources == Resources.model_validate(resources)
    h.service.db.close()
    from agent_adapter.service import AdapterService

    h.service = AdapterService(h.config, h.driver)
    assert await h.service.desired_resources() == Resources.model_validate(resources)
