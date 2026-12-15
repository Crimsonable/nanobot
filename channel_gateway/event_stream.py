"""Forward request-scoped SSE and time out connections without new events."""
import asyncio
import re
from urllib.parse import quote

import httpx
from fastapi import Request
from fastapi.responses import Response, StreamingResponse

# The adapter writes LF. Preserve CRLF frames from other protocol implementations.
_FRAME_END = re.compile(rb"\r?\n\r?\n|\r\r")


async def forward_events(upstream, idle_seconds, *, on_progress=None):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + idle_seconds
    chunks = upstream.aiter_bytes()
    pending = bytearray()
    last_id = None
    while loop.time() < deadline:
        try:
            async with asyncio.timeout_at(deadline):
                chunk = await anext(chunks)
        except (TimeoutError, httpx.ReadTimeout, StopAsyncIteration):
            return
        previous = len(pending)
        pending.extend(chunk)
        start = 0
        for boundary in _FRAME_END.finditer(pending, max(0, previous - 3)):
            fields = pending[start:boundary.start()].splitlines()
            start = boundary.end()
            event_id = None
            terminal = False
            has_data = False
            for line in fields:
                if line.startswith(b"id:"):
                    event_id = bytes(line[3:]).removeprefix(b" ")
                elif line.startswith(b"event:"):
                    terminal = line[6:].removeprefix(b" ") == b"adapter.result"
                elif line == b"data" or line.startswith(b"data:"):
                    has_data = True
            if has_data:
                if terminal:
                    if on_progress is not None:
                        on_progress(loop.time() + idle_seconds)
                    yield chunk[:start - previous]
                    return
                if event_id is None or event_id != last_id:
                    deadline = loop.time() + idle_seconds
                    last_id = event_id
                    if on_progress is not None:
                        on_progress(deadline)
        del pending[:start]
        yield chunk


class EventStreamProxy(Response):
    """Keep the upstream connection open for the lifetime of the downstream response."""

    def __init__(self, http, request_id, *, initial, idle_seconds):
        super().__init__()
        self.http = http
        self.path = "/v1/requests/" + quote(request_id, safe="") + "/events/stream"
        self.initial = initial
        self.idle_seconds = idle_seconds

    async def __call__(self, scope, receive, send):
        request = Request(scope)
        headers = {"Accept": "text/event-stream", "Accept-Encoding": "identity"}
        if "last-event-id" in request.headers:
            headers["Last-Event-ID"] = request.headers["last-event-id"]
        elif self.initial:
            headers["X-Gateway-Initial-Stream"] = "1"
        async with self.http.stream("GET", self.path, params=request.query_params.multi_items(),
                                    headers=headers, timeout=httpx.Timeout(30, read=self.idle_seconds)) as upstream:
            forwarded = {key: upstream.headers[key] for key in (
                "content-type", "content-encoding", "cache-control", "retry-after", "vary") if key in upstream.headers}
            forwarded["X-Accel-Buffering"] = "no"
            if upstream.is_error:
                forwarded.pop("content-encoding", None)  # aread() decodes the error body.
                response = Response(await upstream.aread(), upstream.status_code, forwarded)
            else:
                forwarded.pop("content-encoding", None)  # Event framing uses decoded bytes.
                response = StreamingResponse(forward_events(upstream, self.idle_seconds), upstream.status_code, forwarded)
            response.background = self.background
            await response(scope, receive, send)
