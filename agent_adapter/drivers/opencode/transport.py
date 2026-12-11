"""Native SSE framing and message access private to the OpenCode driver."""
import json
from urllib.parse import quote


def compact_uploads(value):
    """Strip file bodies only from the observer's private copy, never from execution."""
    if isinstance(value, dict):
        value.pop("content_base64", None)
        for item in value.values():
            compact_uploads(item)
    elif isinstance(value, list):
        for item in value:
            compact_uploads(item)


async def sse(response):
    response.raise_for_status()
    if response.headers.get("content-type", "").split(";", 1)[0] != "text/event-stream":
        raise ValueError("expected native SSE")
    data = []
    async for line in response.aiter_lines():
        if not line:
            if data:
                event = json.loads("\n".join(data))
                data.clear()
                if event.get("type", "").startswith("session.tool."):
                    compact_uploads(event["data"])
                yield event
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))


async def messages(client, session_id, *, message_id=None, since=None):
    """Read the native projected timeline, newest pages first to bound history reads."""
    # Keep previous turns (including old, unredacted uploads) out of the
    # common first read. The cursor still covers arbitrarily long turns.
    result, params = [], {"order": "desc", "limit": 2}
    path = "/api/session/" + quote(session_id, safe="") + "/message"
    while True:
        response = await client.get(path, params=params)
        response.raise_for_status()
        page = response.json()
        del response
        for message in page["data"]:
            if message.get("type") == "assistant":
                for part in message.get("content", []):
                    if part.get("type") == "tool":
                        compact_uploads(part["state"])
        result.extend(page["data"])
        if any(m["id"] == message_id or (since is not None and m["time"]["created"] < since)
               for m in page["data"]):
            break
        cursor = page.get("cursor", {}).get("next")
        if not cursor:
            break
        params = {"limit": 32, "cursor": cursor}
    result.reverse()
    if message_id is not None:
        start = next((i for i, m in enumerate(result) if m["id"] == message_id), None)
        if start is None:
            return []
        result = result[start:]
    return result
