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


async def test_artifact_forwarding_returns_tool_result_and_registers_final_receipt(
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
    writes_before = h.service.db.db.total_changes
    for _ in range(2):
        response = await h.http.post(
            "/v1/requests/r/artifacts/a?filename=report.txt",
            content=b"data",
            headers={"x-root-session-id": "ses_contract"},
        )
        assert response.status_code == 200, response.text
        assert response.json() == attachment.model_dump(mode="json")
    assert requests[0].url.path == "/internal/attachments/web/r/a"
    assert requests[0].headers["x-adapter-token"] == "test-token"
    assert requests[0].headers["x-bucket-id"] == "contract"
    assert len(requests) == 2
    assert h.service.record("r")["artifacts"] == [attachment.model_dump(mode="json")]
    assert h.service.db.db.total_changes == writes_before + 1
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


async def test_saved_receipt_is_added_to_final_result(adapter):
    h = adapter
    await h.enqueue()
    row = h.service.record("r")
    h.service.db.put(
        "request", "r", {**row, "artifacts": [Attachment(attachment_id="a").model_dump()]}
    )
    h.service.finish(row, Result(request_id="r", status="completed", content="done"))
    assert h.service.snapshot("r")["result"]["attachments"][0]["attachment_id"] == "a"


@pytest.mark.parametrize("close_during_upload", ["cancel", "timeout", "complete"])
async def test_artifact_ack_after_request_closes_is_not_registered(adapter, monkeypatch, close_during_upload):
    h = adapter
    await h.enqueue()

    async def respond(request):
        await request.aread()
        row = h.service.record("r")
        if close_during_upload == "cancel":
            await h.cancel("r")
        elif close_during_upload == "timeout":
            row["submit"]["deadline_at"] = 1
            h.service.db.put("request", "r", row)
        else:
            h.service.finish(row, Result(request_id="r", status="completed"))
        return httpx.Response(200, json=Attachment(attachment_id="a").model_dump())

    gateway_transport(monkeypatch, respond)
    response = await h.http.post("/v1/requests/r/artifacts/a", content=b"data",
                                 headers={"x-root-session-id": "ses_contract"})
    assert response.status_code == 409 and response.json()["error"]["code"] == "REQUEST_CLOSED"
    assert h.service.record("r")["artifacts"] == []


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


@pytest.mark.parametrize("reference", [{"url": "https://files.test/a"}, {"delivered": True}])
async def test_receipt_survives_restart_and_is_in_snapshot_and_terminal_event(adapter, reference):
    h = adapter
    await h.enqueue()
    attachment = Attachment(attachment_id="a", filename="report.txt", **reference)
    returned = await h.service.register_artifact("r", "ses_contract", attachment)
    assert returned == attachment.model_dump(mode="json")
    await h.restart_adapter()
    h.service.finish(h.service.record("r"), Result(request_id="r", status="completed", content="done"))
    result = h.service.snapshot("r")["result"]
    assert result["attachments"] == [returned]
    terminal = h.service.events("r", 0)[-1]
    assert terminal["event"] == "adapter.result" and terminal["data"]["attachments"] == [returned]


async def test_cancelled_final_result_does_not_redeliver_saved_attachments(adapter):
    h = adapter
    await h.enqueue()
    await h.service.register_artifact("r", "ses_contract", Attachment(attachment_id="a", delivered=True))
    result = await h.cancel("r")
    assert result["result"]["attachments"] == []
