import httpx
import pytest

from agent_backend.models import Attachment, Result

pytestmark = pytest.mark.business


def gateway_transport(monkeypatch, response):
    original = httpx.AsyncClient
    monkeypatch.setattr(
        "agent_adapter.server.httpx.AsyncClient",
        lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(response)),
    )


async def test_artifact_forwarding_is_authenticated_idempotent_and_joined_to_result(
    adapter, monkeypatch
):
    h = adapter
    await h.enqueue()
    requests = []
    attachment = Attachment(
        attachment_id="a", filename="report.txt", size=4, url="https://files.test/a"
    )

    async def respond(request):
        requests.append(request)
        assert await request.aread() == b"data"
        return httpx.Response(200, json=attachment.model_dump(mode="json"))

    gateway_transport(monkeypatch, respond)
    for _ in range(2):
        response = await h.http.post(
            "/v1/requests/r/artifacts/a?filename=report.txt",
            content=b"data",
            headers={"x-root-session-id": "ses_contract"},
        )
        assert response.status_code == 200, response.text
    assert requests[0].url.path == "/internal/attachments/web/r/a"
    assert requests[0].headers["x-adapter-token"] == "test-token"
    assert requests[0].headers["x-bucket-id"] == "contract"
    assert len(h.service.record("r")["artifacts"]) == 1
    h.service.finish(
        h.service.record("r"), Result(request_id="r", status="failed", error="EMPTY_RESULT")
    )
    result = h.service.snapshot("r")["result"]
    assert result["status"] == "completed" and result["error"] is None
    assert result["attachments"] == [attachment.model_dump(mode="json")]


@pytest.mark.parametrize(
    "invalid", ["root", "cancel", "expired", "completed", "too-large", "mismatch"]
)
async def test_artifact_boundaries_do_not_persist_invalid_publications(
    adapter, monkeypatch, invalid
):
    h = adapter
    await h.enqueue(deadline_at=1 if invalid == "expired" else 4_000_000_000)
    if invalid == "cancel":
        await h.cancel("r")
    if invalid == "completed":
        h.service.finish(h.service.record("r"), Result(request_id="r", status="completed"))
    h.config.limits.file_bytes = 2 if invalid == "too-large" else 100

    async def respond(request):
        await request.aread()
        return httpx.Response(
            200,
            json=Attachment(attachment_id="wrong" if invalid == "mismatch" else "a").model_dump(),
        )

    gateway_transport(monkeypatch, respond)
    response = await h.http.post(
        "/v1/requests/r/artifacts/a",
        content=b"data",
        headers={"x-root-session-id": "wrong" if invalid == "root" else "ses_contract"},
    )
    assert (
        response.status_code
        == {
            "root": 403,
            "cancel": 409,
            "expired": 409,
            "completed": 409,
            "too-large": 413,
            "mismatch": 503,
        }[invalid]
    )
    assert h.service.record("r")["artifacts"] == []


async def test_cancelled_result_never_delivers_already_uploaded_artifacts(adapter):
    h = adapter
    await h.enqueue()
    row = h.service.record("r")
    h.service.db.put(
        "request", "r", {**row, "artifacts": [Attachment(attachment_id="a").model_dump()]}
    )
    result = await h.cancel("r")
    assert result["result"]["attachments"] == []


async def test_callback_token_is_limited_to_artifact_route(tmp_path, monkeypatch):
    from adapter_harness import ReferenceDriver, bucket_config

    from agent_adapter.server import create_app

    captured = {}

    def factory(config, token):
        captured["token"] = token
        return ReferenceDriver(config)

    monkeypatch.setattr("agent_adapter.server.create_driver", factory)
    app = create_app(bucket_config(tmp_path), "bucket-token")
    try:
        async with httpx.AsyncClient(
            base_url="http://adapter",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": "Bearer " + captured["token"]},
        ) as http:
            assert (await http.get("/v1/health")).status_code == 401
            assert (await http.put("/v1/configuration", json={})).status_code == 401
            assert (await http.post("/v1/requests/missing/artifacts/a")).status_code == 404
    finally:
        await app.state.service.close()
