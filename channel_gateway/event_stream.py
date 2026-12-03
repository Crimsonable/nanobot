"""HTTP streaming proxy. SSE bytes and replay semantics belong to the upstream."""
import httpx
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask


async def proxy_stream(http, path, request, defaults=None):
    params = list(request.query_params.multi_items())
    for key, value in (defaults or {}).items():
        if key not in request.query_params:
            params.append((key, value))
    headers = {"Accept": "text/event-stream", "Accept-Encoding": "identity"}
    if "last-event-id" in request.headers:
        headers["Last-Event-ID"] = request.headers["last-event-id"]
    upstream = await http.send(http.build_request("GET", path, params=params, headers=headers,
        timeout=httpx.Timeout(30, read=None)), stream=True)
    forwarded = {key: upstream.headers[key] for key in (
        "content-type", "content-encoding", "cache-control", "retry-after", "vary") if key in upstream.headers}
    forwarded["X-Accel-Buffering"] = "no"
    if upstream.is_error:
        try:
            return Response(await upstream.aread(), status_code=upstream.status_code,
                headers={k: v for k, v in forwarded.items() if k != "content-encoding"})
        finally:
            await upstream.aclose()

    async def relay():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(relay(), status_code=upstream.status_code, headers=forwarded,
        background=BackgroundTask(upstream.aclose))
