"""Small HTTP client for the pinned native OpenCode API; no execution engine."""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from agent_adapter.drivers.opencode.transport import messages


class OpenCode:
    def __init__(self, endpoint: dict):
        self.version = None
        self.http = httpx.AsyncClient(base_url=endpoint["url"],
            auth=("opencode", endpoint["password"]), timeout=30, trust_env=False)

    async def close(self):
        await self.http.aclose()

    async def call(self, method, path, **kwargs):
        response = await self.http.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json() if response.content else None

    async def ready(self):
        info = await self.call("GET", "/api/info")
        self.version = info["version"].removeprefix("v")
        if self.version not in {"2.3.2", "2.5.1"}:
            raise RuntimeError("unsupported OpenCode version (expected 2.3.2 or 2.5.1)")
        state = await self.call("GET", "/api/experimental/migration/v1")
        if state["status"] == "error":
            raise RuntimeError("OpenCode storage migration failed")
        return state["status"] == "completed"

    async def session(self, session_id):
        return (await self.call("GET", f"/api/session/{session_id}"))["data"]

    async def create_session(self, session_id, directory, owner):
        try:
            info = await self.session(session_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            info = (await self.call("POST", "/api/session", json={"id": session_id,
                "location": {"directory": str(directory)},
                "metadata": {"managed": owner},
                # The plugin evaluates the mounted policy for each tool invocation.
                "permissions": [{"action": "*", "resource": "*", "effect": "allow"}]}))["data"]
        if info.get("metadata", {}).get("managed") != owner or Path(info["location"]["directory"]) != directory:
            raise PermissionError("native session ownership mismatch")
        return info

    async def submit(self, native, text, metadata):
        sid, mid = native["session_id"], native["message_id"]
        if metadata.get("model_config_ref"):
            # Plugins initialize per workspace. A healthy server can still have an empty catalogue.
            directory = (await self.session(sid))["location"]["directory"]
            async with asyncio.timeout(10):
                while True:
                    plugins = await self.call("GET", "/api/plugin", params={"location[directory]": directory})
                    managed = next((p for p in plugins["data"] if p.get("id") == "managed-bucket"), None)
                    if managed is not None:
                        if managed["state"]["status"] != "active":
                            raise RuntimeError("managed model plugin failed to initialize")
                        break
                    await asyncio.sleep(0.1)
        # Native inbox IDs are durable idempotency keys, including after delivery.
        response = await self.http.post(f"/api/session/{sid}/prompt", json={
            "id": mid, "text": text, "metadata": {"managed": metadata}, "delivery": "queue"})
        if response.status_code == 409:
            pending = await self.inbox(sid)
            existing = next((p.get("payload", {}) for p in pending if p["id"] == mid), None)
            if existing is None:
                message = await self.http.get(f"/api/session/{sid}/message/{mid}")
                if message.status_code != 404:
                    message.raise_for_status()
                    existing = message.json()["data"]
            if existing and existing.get("metadata", {}).get("managed") == metadata:
                return
        response.raise_for_status()

    async def inbox(self, session_id):
        return (await self.call("GET", f"/api/session/{session_id}/inbox"))["data"]

    async def forms(self, session_id):
        return (await self.call("GET", f"/api/session/{session_id}/form"))["data"]

    async def dismiss_question(self, session_id, form_id, *, message=None):
        # Omitting message interrupts the step. Even an empty message tells V2 to continue.
        response = await self.http.delete(f"/api/session/{session_id}/form/{form_id}",
                                          params={} if message is None else {"message": message})
        if response.status_code in (404, 409):  # Already answered, cancelled or gone.
            return False
        response.raise_for_status()
        return True

    async def wake_input(self, session_id, message_id):
        # V2 wakes an existing inbox item when its delivery changes to steer.
        # It may have been consumed/cancelled between our last read and PATCH.
        response = await self.http.patch(f"/api/session/{session_id}/inbox/{message_id}",
                                         json={"delivery": "steer"})
        if response.status_code not in (404, 409):
            response.raise_for_status()

    async def children(self, session_id):
        result, params = [], {"parentID": session_id, "limit": 100}
        while True:
            page = await self.call("GET", "/api/session", params=params)
            result.extend(page["data"])
            cursor = page.get("cursor", {}).get("next")
            if not cursor:
                return result
            params["cursor"] = cursor

    async def tree(self, session_id, *, missing_ok=False):
        try:
            result = [await self.session(session_id)]
        except httpx.HTTPStatusError as exc:
            if missing_ok and exc.response.status_code == 404:
                return []
            raise
        seen = {session_id}
        for info in result:
            for child in await self.children(info["id"]):
                if child["id"] not in seen:
                    result.append(child)
                    seen.add(child["id"])
        return result

    async def busy(self):
        """Native ownership, durable inboxes and jobs are the source of truth."""
        if (await self.call("GET", "/api/session/active"))["data"]:
            return True
        if (await self.call("GET", "/api/experimental/job"))["data"]:
            return True
        params = {"limit": 100}
        while True:
            page = await self.call("GET", "/api/session", params=params)
            for offset in range(0, len(page["data"]), 8):
                inboxes = await asyncio.gather(*(self.inbox(s["id"])
                    for s in page["data"][offset:offset + 8]))
                if any(inboxes):
                    return True
            cursor = page.get("cursor", {}).get("next")
            if not cursor:
                break
            params = {"limit": 100, "cursor": cursor}
        # An inbox can have been consumed while we were enumerating sessions.
        return bool((await self.call("GET", "/api/session/active"))["data"]
                    or (await self.call("GET", "/api/experimental/job"))["data"])

    async def idle(self, sessions, *, ignore_inbox=None):
        active = (await self.call("GET", "/api/session/active"))["data"]
        if any(info["id"] in active for info in sessions):
            return False
        for info in sessions:
            if info["id"] != ignore_inbox and await self.inbox(info["id"]):
                return False
        if not sessions:
            return True
        jobs = await self.call("GET", "/api/experimental/job", params={
            "sessionID": sessions[0]["id"], "descendants": "true"})
        return not jobs["data"]

    async def interrupt(self, session_id):
        await self.call("POST", f"/api/session/{session_id}/interrupt")
        await self.call("POST", f"/api/experimental/session/{session_id}/wait")

    async def cancel_input(self, native):
        sid, mid = native["session_id"], native["message_id"]
        await self.call("DELETE", f"/api/session/{sid}/inbox/{mid}")
        timeline = await messages(self.http, sid, message_id=mid)
        # A subsequent native user turn already owns the foreground execution.
        if not timeline or any(m["type"] == "user" for m in timeline[1:]):
            return
        for info in reversed(await self.tree(sid)):
            await self.interrupt(info["id"])

    async def export_session(self, session_id):
        return (await self.call("GET", f"/api/experimental/session/{session_id}/export"))["data"]

    async def import_session(self, data, directory):
        response = await self.http.post("/api/experimental/session/import",
            json={**data, "location": {"directory": str(directory)}})
        if response.status_code != 409:
            response.raise_for_status()

    async def delete_session(self, session_id):
        response = await self.http.delete(f"/api/session/{session_id}")
        if response.status_code != 404:
            response.raise_for_status()
