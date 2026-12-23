"""Native SSE framing and message access private to the OpenCode driver."""
import json
import time
from collections import deque
from itertools import islice
from urllib.parse import quote
from uuid import uuid4

RECONCILE_STREAM_SECONDS = 2


class NativeEvents:
    """Bounded SSE history shared by independent, transactionally checkpointed readers."""

    def __init__(self, capacity=4096):
        self._events = deque(maxlen=capacity)
        self.position = 0
        self.invalidate()

    def invalidate(self):
        # Keep buffered events for full projection, but never trust offsets across a gap.
        self.epoch = uuid4().hex

    def append(self, event):
        self._events.append(event)
        self.position += 1

    def extend(self, events):
        for event in events:
            self.append(event)

    def __iter__(self):
        return iter(self._events)

    def __len__(self):
        return len(self._events)

    def cursor(self):
        return {"epoch": self.epoch, "position": self.position, "checked": time.monotonic()}

    def since(self, cursor):
        """An empty or invalid tail always falls back to a native snapshot."""
        count = self.position - cursor["position"]
        if (cursor["epoch"] != self.epoch or not 0 < count <= len(self)
                or time.monotonic() - cursor["checked"] >= RECONCILE_STREAM_SECONDS):
            return []
        tail = list(islice(reversed(self._events), count))
        tail.reverse()
        return tail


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


async def messages(client, session_id, *, message_id=None, since=None, through_user=False):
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
        done = False
        for message in page["data"]:
            if through_user:
                # Scan beyond the visible window only for its owning input.
                # Avoid retaining or projecting earlier large tool outputs.
                before = since is None or message["time"]["created"] < since
                if message["type"] == "user" and (before or message["time"]["created"] == since):
                    result.append(message)
                    done = True
                    break
                if before:
                    continue
            if message.get("type") == "assistant":
                for part in message.get("content", []):
                    if part.get("type") == "tool":
                        compact_uploads(part["state"])
            result.append(message)
        if not through_user:
            done = any(m["id"] == message_id or (since is not None and m["time"]["created"] < since)
                       for m in page["data"])
        if done:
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
