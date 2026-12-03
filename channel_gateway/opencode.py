"""Native SSE proxy and JSON reply reader. No event conversion or replay store."""
import time
from urllib.parse import quote

from agent_backend.models import Result
from agent_backend.native_sse import messages
from agent_backend.opencode import OpenCode
from channel_gateway.event_stream import proxy_stream
from channel_gateway.native_reply import accumulate, result_for, snapshot_events

TITLE_WAIT_SECONDS = 5.0


class NativeGateway:
    def __init__(self, service):
        self.service = service
        self.connections = {}

    async def connection(self, bucket_id):
        bucket = await self.service.control.bucket(bucket_id)
        endpoint = bucket.get("opencode")
        if not endpoint:
            raise ConnectionError("OpenCode endpoint not registered")
        current = self.connections.get(bucket_id)
        if current is None or current["endpoint"] != endpoint:
            if current:
                await current["native"].close()
            native = OpenCode(endpoint)
            current = {"endpoint": endpoint, "native": native, "http": native.http}
            self.connections[bucket_id] = current
        return current

    async def stream(self, row, request):
        remote = await self.service.control.request(row["frontend_id"], row["request_id"])
        connection = await self.connection(remote["bucket_id"])
        sid = remote["native"]["session_id"]
        return await proxy_stream(connection["http"],
            "/api/experimental/session/" + quote(sid, safe="") + "/log", request,
            {"after": "0", "follow": "true"})

    async def read_reply(self, row, connection):
        native, client = row["native"], connection["http"]
        state = row.setdefault("_native_reply", {})
        # Titles are generated independently of the reply and may precede the
        # first assistant event. Read the root snapshot outside message filters.
        tree = await connection["native"].tree(native["session_id"])
        row["session_title"] = tree[0].get("title")
        history = await messages(client, native["session_id"], message_id=native["message_id"])
        if not history:
            return state
        boundary = next((i for i, m in enumerate(history[1:], 1) if m["type"] == "user"), len(history))
        has_next = boundary < len(history)
        history = history[:boundary]
        state["settled"] = has_next or (history[-1]["type"] == "idle" and await connection["native"].idle(tree))
        state["outcome"] = history[-1] if history[-1]["type"] == "idle" else None
        if has_next and not state["outcome"]:
            # The native drain can deliver the next queued input without an idle
            # marker. Delivery is the authoritative boundary between these replies.
            last = next((m for m in reversed(history) if m["type"] == "assistant"), {})
            error = last.get("error")
            state["outcome"] = {"outcome": "failed" if error else "succeeded", "error": error}
        reply = {}
        for event in snapshot_events(native["session_id"], history):
            accumulate(reply, event)
        # Usage is recomputed from the authoritative snapshot, never added twice
        # when an event and its recovered snapshot describe the same native step.
        state.update(steps=reply.get("steps", {}), usage=reply.get("usage", {}), execution=reply.get("execution"))
        if has_next:
            state["execution"] = "session.execution." + state["outcome"]["outcome"]
        return state

    async def poll(self, row):
        request_id = row["request_id"]
        remote = await self.service.control.request(row["frontend_id"], request_id)
        row.update(native=remote.get("native"), status=remote["status"], submit=remote["submit"])
        terminal = remote.get("result")
        missing = terminal and terminal.get("error") == "BUCKET_MISSING_EXECUTION_INTERRUPTED"
        state = {}
        if row.get("native") and remote.get("admitted") and not missing:
            state = await self.read_reply(row, await self.connection(row["bucket_id"]))
        if not terminal and state.get("settled"):
            remote = await self.service.control.request(row["frontend_id"], request_id)
            terminal = remote.get("result")
            if remote.get("cancel_requested") and not terminal:
                return None
        if not terminal and state.get("settled"):
            outcome = state["outcome"]
            error = outcome.get("error")
            terminal = {"request_id": request_id, "status": {"succeeded": "completed", "failed": "failed",
                "interrupted": "cancelled"}[outcome["outcome"]],
                "error": error.get("message", str(error)) if isinstance(error, dict) else error}
        if not terminal:
            return None
        if (terminal["status"] == "completed" and row.get("native") and not missing
                and not row.get("session_title") and not row.get("_query")):
            now = time.time()
            until = state.setdefault("title_wait_until", min(now + TITLE_WAIT_SECONDS, row["submit"]["deadline_at"] - 1))
            if now < until:
                return None
        attachments = self.service.artifacts.attachments(request_id)
        if row["submit"]["content"].strip().lower() == "/cancel" and terminal["status"] == "completed":
            return Result(**terminal, content="停止请求已处理。")
        if row.get("native") and not missing:
            return result_for(terminal, state, attachments)
        return Result(**terminal, attachments=attachments, partial=bool(attachments))

    async def close(self):
        for connection in self.connections.values():
            await connection["native"].close()
