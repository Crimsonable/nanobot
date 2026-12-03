import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.requests import Request
from test_gateway import accept
from test_gateway import system as system


class Bytes(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.closed = chunks, False
    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
            await asyncio.sleep(0)
    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_sse_bytes_and_upstream_cursor_are_forwarded_unchanged(system):
    app, cu, _ = system
    gw = app.state.service
    await accept(system, stream=True)
    chunks = [b": heartbeat\r\n\r\nretry: 2345\n", b"id: native:72\nevent: vendor.custom\ndata: { ",
              '"text":"你好"'.encode(), b" }\ndata: second-line\n\n"]
    wire = Bytes(chunks)
    observed = []
    def respond(request):
        observed.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream", "cache-control": "no-cache"}, stream=wire)
    async with httpx.AsyncClient(base_url="http://upstream", transport=httpx.MockTransport(respond)) as upstream:
        gw.backend.client = AsyncMock(return_value=type("Client", (), {"http": upstream})())
        gw.intake.submit = AsyncMock(side_effect=AssertionError("reconnect must not resubmit"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
            response = await http.get("/requests/web/r/events?after=72&follow=false", headers={"Last-Event-ID": "native:72"})
        assert response.content == b"".join(chunks)
        assert response.headers["content-type"] == "text/event-stream"
        assert observed[0].headers["last-event-id"] == "native:72"
        assert observed[0].url.params["after"] == "72" and observed[0].url.params["follow"] == "false"
        assert observed[0].url.path == "/v1/requests/r/events/stream"
        assert wire.closed and not gw.db.records("request")
        assert not cu.db.get("request", "r").get("cancel_requested")


@pytest.mark.asyncio
async def test_post_reconnect_uses_upstream_not_gateway_history(system):
    app, _, _ = system
    gw = app.state.service
    await accept(system, stream=True)
    async with httpx.AsyncClient(base_url="http://upstream", transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Bytes([b"data: unchanged\n\n"])))) as upstream:
        gw.backend.client = AsyncMock(return_value=type("Client", (), {"http": upstream})())
        gw.intake.submit = AsyncMock(side_effect=AssertionError("must not resubmit"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
            response = await http.post("/inbound-sync/web", headers={"Last-Event-ID": "7"}, json={
                "request_id": "r", "user_id": "alice", "content": "hello", "stream": True})
        assert response.content == b"data: unchanged\n\n"


@pytest.mark.asyncio
async def test_upstream_rejection_is_returned_before_streaming(system):
    app, _, _ = system
    gw = app.state.service
    await accept(system)
    async with httpx.AsyncClient(base_url="http://upstream", transport=httpx.MockTransport(
            lambda _: httpx.Response(429, headers={"content-type": "application/json", "retry-after": "5"},
                                     content=b'{"error":"upstream busy"}'))) as upstream:
        gw.backend.client = AsyncMock(return_value=type("Client", (), {"http": upstream})())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
            response = await http.get("/requests/web/r/events")
        assert response.status_code == 429 and response.content == b'{"error":"upstream busy"}'
        assert response.headers["retry-after"] == "5"


@pytest.mark.asyncio
async def test_disconnect_closes_upstream_without_cancelling_execution(system):
    app, cu, _ = system
    gw = app.state.service
    row = await accept(system)
    wire = Bytes([b"data: first\n\n", b"data: second\n\n"])
    async with httpx.AsyncClient(base_url="http://upstream", transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=wire))) as upstream:
        gw.backend.client = AsyncMock(return_value=type("Client", (), {"http": upstream})())
        response = await gw.backend.stream(row, Request({"type": "http", "headers": [], "query_string": b""}))
        assert await anext(response.body_iterator) == b"data: first\n\n"
        await response.body_iterator.aclose()
        assert wire.closed
    assert not cu.db.get("request", "r").get("cancel_requested")
