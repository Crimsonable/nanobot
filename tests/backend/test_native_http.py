import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_adapter.drivers.opencode.client import OpenCode
from agent_adapter.drivers.opencode.transport import messages, sse


async def test_unsupported_engine_is_rejected_before_migration_probe():
    native = OpenCode({"url": "http://native", "password": "test"})
    native.call = AsyncMock(return_value={"version": "v2.4.0"})
    try:
        with pytest.raises(RuntimeError, match="expected 2.5.1"):
            await native.ready()
        native.call.assert_awaited_once_with("GET", "/api/info")
    finally:
        await native.close()


@pytest.mark.parametrize("status", ["active", "failed"])
async def test_request_model_waits_for_workspace_plugin_before_enqueue(status):
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/session/s":
            return httpx.Response(200, json={"data": {"location": {"directory": "/user/work"}}})
        if request.url.path == "/api/plugin":
            assert request.url.params["location[directory]"] == "/user/work"
            data = [] if len(calls) == 2 else [{"id": "managed-bucket", "state": {"status": status}}]
            return httpx.Response(200, json={"data": data})
        assert request.url.path == "/api/session/s/prompt" and status == "active"
        return httpx.Response(200)

    native = OpenCode({"url": "http://native", "password": "test"})
    await native.close()
    async with httpx.AsyncClient(base_url="http://native", transport=httpx.MockTransport(respond)) as native.http:
        submit = native.submit({"session_id": "s", "message_id": "m"}, "first", {"model_config_ref": "ref"})
        if status == "active":
            await submit
        else:
            with pytest.raises(RuntimeError, match="managed model plugin"):
                await submit
    assert calls.count(("GET", "/api/plugin")) == 2
    assert calls.count(("POST", "/api/session/s/prompt")) == (status == "active")


@pytest.mark.parametrize("status", [204, 404, 409, 503])
async def test_queue_wakeup_only_patches_existing_input(status):
    def respond(request):
        assert request.method == "PATCH"
        assert request.url.path == "/api/session/s/inbox/msg_1"
        assert json.loads(request.content) == {"delivery": "steer"}
        return httpx.Response(status)

    native = OpenCode({"url": "http://native", "password": "test"})
    await native.http.aclose()
    native.http = httpx.AsyncClient(base_url="http://native", transport=httpx.MockTransport(respond))
    try:
        if status == 503:
            with pytest.raises(httpx.HTTPStatusError):
                await native.wake_input("s", "msg_1")
        else:
            await native.wake_input("s", "msg_1")
    finally:
        await native.close()


async def test_upload_bodies_pruned_before_sse_buffering_and_history_projection():
    args = {"filename": "part.bin", "content_base64": "A" * 1_000_000}
    state = {"input": {"code": "upload()"}, "metadata": {
        "toolCalls": [{"tool": "office_upload_file", "status": "completed", "input": args}]},
        "content": [{"type": "text", "text": "receipt"}]}
    frame = {"type": "session.tool.progress", "data": {"metadata": state["metadata"]}}
    response = httpx.Response(200, headers={"content-type": "text/event-stream"},
        content="data: " + json.dumps(frame) + "\n\n", request=httpx.Request("GET", "http://native"))
    events = [e async for e in sse(response)]
    expected = {"toolCalls": [{"tool": "office_upload_file", "status": "completed",
                               "input": {"filename": "part.bin"}}]}
    assert events[0]["data"]["metadata"] == expected
    history = {"data": [{"id": "assistant", "type": "assistant",
                         "content": [{"type": "tool", "state": state}]}]}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=history))
    async with httpx.AsyncClient(base_url="http://native", transport=transport) as http:
        items = await messages(http, "s")
    assert items[0]["content"][0]["state"] == {**state, "metadata": expected}
    assert len(args["content_base64"]) == 1_000_000


@pytest.mark.asyncio
async def test_paginated_history_uses_cursor_without_repeating_order():
    queries = []

    def response(request):
        queries.append(dict(request.url.params))
        if "cursor" not in request.url.params:
            return httpx.Response(
                200,
                json={"data": [{"id": "answer", "type": "assistant"}], "cursor": {"next": "old"}},
            )
        return httpx.Response(200, json={"data": [{"id": "input", "type": "user"}], "cursor": {}})

    async with httpx.AsyncClient(
        base_url="http://native", transport=httpx.MockTransport(response)
    ) as http:
        assert [m["id"] for m in await messages(http, "s", message_id="input")] == [
            "input",
            "answer",
        ]
    assert queries == [{"order": "desc", "limit": "2"}, {"limit": "32", "cursor": "old"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [False, True])
@pytest.mark.parametrize("same", [False, True])
async def test_conflict_requires_matching_persisted_native_input(delivered, same):
    metadata = {"request_id": "r", "deadline_at": 123}
    existing = {
        "id": "input",
        "metadata": {"managed": metadata if same else {"request_id": "foreign"}},
    }

    def response(request):
        if request.method == "POST":
            return httpx.Response(409)
        if request.url.path.endswith("/inbox"):
            return httpx.Response(
                200, json={"data": [] if delivered else [{"id": "input", "payload": existing}]}
            )
        assert request.url.path == "/api/session/s/message/input"
        return httpx.Response(200, json={"data": existing})

    native = OpenCode({"url": "http://native", "password": "test"})
    await native.http.aclose()
    native.http = httpx.AsyncClient(
        base_url="http://native", transport=httpx.MockTransport(response)
    )
    try:
        if same:
            await native.submit({"session_id": "s", "message_id": "input"}, "hi", metadata)
        else:
            with pytest.raises(httpx.HTTPStatusError):
                await native.submit({"session_id": "s", "message_id": "input"}, "hi", metadata)
    finally:
        await native.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timeline", [[], [{"id": "input", "type": "user"}, {"id": "next", "type": "user"}]]
)
async def test_queued_or_old_input_cancel_does_not_interrupt_current_turn(timeline):
    calls = []

    def response(request):
        calls.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"data": list(reversed(timeline)), "cursor": {}})

    native = OpenCode({"url": "http://native", "password": "test"})
    await native.http.aclose()
    native.http = httpx.AsyncClient(
        base_url="http://native", transport=httpx.MockTransport(response)
    )
    try:
        await native.cancel_input({"session_id": "s", "message_id": "input"})
        assert calls == [
            ("DELETE", "/api/session/s/inbox/input"),
            ("GET", "/api/session/s/message"),
        ]
    finally:
        await native.close()


@pytest.mark.asyncio
async def test_interrupt_always_waits_for_native_cleanup():
    calls = []

    def response(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"interrupted": False})

    native = OpenCode({"url": "http://native", "password": "test"})
    await native.http.aclose()
    native.http = httpx.AsyncClient(
        base_url="http://native", transport=httpx.MockTransport(response)
    )
    try:
        await native.interrupt("s")
        assert calls == ["/api/session/s/interrupt", "/api/experimental/session/s/wait"]
    finally:
        await native.close()
