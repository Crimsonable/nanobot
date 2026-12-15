import asyncio
import gzip
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.requests import ClientDisconnect
from test_gateway import accept
from test_gateway import system as system

from channel_gateway.event_stream import forward_events


class Bytes(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.closed = chunks, False
    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
            await asyncio.sleep(0)
    async def aclose(self):
        self.closed = True


async def test_each_complete_event_renews_wait_until_terminal_frame():
    async def chunks():
        for seq in range(5):
            await asyncio.sleep(0.1)
            yield f"id: {seq}\nevent: adapter.event\ndata: {{}}\n\n".encode()
        yield b"event: adapter.res"
        yield b"ult\r\ndata: {}\r\n\r"
        yield b"\n: already finished\n\n"
        pytest.fail("Gateway read past the terminal frame")

    result = b"".join([chunk async for chunk in forward_events(SimpleNamespace(aiter_bytes=chunks), 0.35)])
    assert result.count(b"event: adapter.event") == 5
    assert result.endswith(b"event: adapter.result\r\ndata: {}\r\n\r\n")


@pytest.mark.parametrize("noise", [b": ping\n\n", b"id: 1\ndata: repeated\n\n", b"x"])
async def test_heartbeat_duplicate_and_partial_bytes_do_not_renew_wait(noise):
    async def chunks():
        yield b"id: 1\ndata: progress\n\n"
        for _ in range(8):
            await asyncio.sleep(0.05)
            yield noise
        yield b"late result"

    result = b"".join([chunk async for chunk in forward_events(SimpleNamespace(aiter_bytes=chunks), 0.2)])
    assert b"progress" in result and b"late result" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_reconnect_forwards_sse_bytes_and_upstream_cursor_unchanged(system, method):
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
        gw.backend.client = AsyncMock(return_value=SimpleNamespace(http=upstream))
        gw.intake.submit = AsyncMock(side_effect=AssertionError("reconnect must not resubmit"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
            headers = {"Last-Event-ID": "native:72"}
            params = [("after", "72"), ("follow", "false"), ("tag", "one"), ("tag", "two")]
            if method == "GET":
                response = await http.get("/requests/web/r/events", params=params, headers=headers)
            else:
                response = await http.post("/inbound-sync/web", params=params, headers=headers,
                    json={"request_id": "r", "user_id": "alice", "content": "hello", "stream": True})
        assert response.content == b"".join(chunks)
        assert response.headers["content-type"] == "text/event-stream"
        assert observed[0].headers["last-event-id"] == "native:72"
        assert "x-gateway-initial-stream" not in observed[0].headers
        assert observed[0].url.params.multi_items() == params
        assert observed[0].url.path == "/v1/requests/r/events/stream"
        assert observed[0].extensions["timeout"]["read"] == gw.config.limits.request_seconds
        assert wire.closed and not gw.db.records("request")
        assert not cu.db.get("request", "r").get("cancel_requested")


@pytest.mark.asyncio
async def test_failed_upstream_connection_keeps_gateway_error_response(system):
    app, _, _ = system
    gw = app.state.service
    await accept(system, stream=True)

    def unavailable(request):
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(base_url="http://upstream", transport=httpx.MockTransport(unavailable)) as upstream:
        gw.backend.client = AsyncMock(return_value=SimpleNamespace(http=upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
            response = await http.get("/requests/web/r/events")
        assert response.status_code == 503 and response.json() == {"detail": "upstream unavailable"}


@pytest.mark.asyncio
async def test_upstream_rejection_is_returned_before_streaming(system):
    app, _, _ = system
    gw = app.state.service
    await accept(system)
    body = b'{"error":"upstream busy"}'
    wire = Bytes([gzip.compress(body)])
    async with httpx.AsyncClient(base_url="http://upstream", transport=httpx.MockTransport(
            lambda _: httpx.Response(429, headers={"content-type": "application/json", "retry-after": "5",
                                                   "content-encoding": "gzip"}, stream=wire))) as upstream:
        gw.backend.client = AsyncMock(return_value=SimpleNamespace(http=upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
            response = await http.get("/requests/web/r/events")
        assert response.status_code == 429 and response.content == body
        assert response.headers["retry-after"] == "5"
        assert "content-encoding" not in response.headers and wire.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_at", ["http.response.start", "http.response.body", "http.disconnect"])
async def test_disconnect_closes_upstream_without_cancelling_execution(system, disconnect_at):
    app, cu, _ = system
    gw = app.state.service
    row = await accept(system)
    wire = Bytes([b"data: first\n\n", b"data: second\n\n"])
    async with httpx.AsyncClient(base_url="http://upstream", transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=wire))) as upstream:
        gw.backend.client = AsyncMock(return_value=SimpleNamespace(http=upstream))
        response = await gw.backend.stream(row)
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "headers": [], "query_string": b""}
        first_chunk = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body" and not first_chunk.is_set():
                assert message["body"] == b"data: first\n\n"
                first_chunk.set()
            if message["type"] == disconnect_at:
                raise OSError("downstream disconnected")

        async def receive():
            await first_chunk.wait()
            return {"type": "http.disconnect"}

        if disconnect_at == "http.disconnect":
            scope["asgi"]["spec_version"] = "2.3"
            await asyncio.wait_for(response(scope, receive, send), 3)
        else:
            with pytest.raises(ClientDisconnect):
                await response(scope, receive, send)
        assert wire.closed
    assert not cu.db.get("request", "r").get("cancel_requested")
