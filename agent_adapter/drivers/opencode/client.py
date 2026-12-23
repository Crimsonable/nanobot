"""Small HTTP client for the pinned native OpenCode API; no execution engine."""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from agent_adapter.drivers.opencode import ENGINE_VERSION
from agent_adapter.drivers.opencode.jobs import JobWatch, generation, latest_owner, request_owner
from agent_adapter.drivers.opencode.transport import messages


class OpenCode:
    def __init__(self, endpoint: dict):
        self.job_watch = JobWatch()
        self.capture_jobs = False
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
        if info["version"].removeprefix("v") != ENGINE_VERSION:
            raise RuntimeError(f"unsupported OpenCode version (expected {ENGINE_VERSION})")
        state = await self.call("GET", "/api/experimental/migration/v1")
        if state["status"] == "error":
            raise RuntimeError("OpenCode storage migration failed")
        if state["status"] == "completed" and self.capture_jobs:
            # The adapter has not opened its listener or started recovery yet.
            self.job_watch.begin(await self.list_jobs())
            self.capture_jobs = False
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

    async def list_jobs(self, root=None):
        params = {"sessionID": root, "descendants": "true"} if root else None
        return (await self.call("GET", "/api/experimental/job", params=params))["data"]

    async def _jobs_block(self, jobs, scope=None):
        # A job can outlive its owning turn. Inspect every candidate in this
        # pass so a large fan-out pays one grace interval, not one per child.
        blocked = False
        for job in jobs:
            key = generation(job)
            if key is None:
                blocked = True
                continue
            _, parent, child, started = key
            try:
                info = await self.session(child)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                # Only an inherited job can be orphaned by a missing session.
                # A child of the current worker may still be registering.
                if key not in self.job_watch.inherited:
                    blocked = True
                    continue
                info, tail = {}, []
            else:
                if info.get("parentID") != parent or await self.inbox(child) or await self.forms(child):
                    self.job_watch.reset({child})
                    blocked = True
                    continue
                tail = (await self.call("GET", f"/api/session/{child}/message",
                                        params={"order": "desc", "limit": 2}))["data"]
            last = tail[0] if tail else {}
            ended = last.get("type") == "idle" and last["time"]["created"] >= started
            # Current-process silent work is protected, including long
            # tools, unless the engine has actually recorded its end.
            if key not in self.job_watch.inherited and not ended:
                self.job_watch.reset({child})
                blocked = True
                continue
            if not self.job_watch.check(key, (job, info.get("id"), info.get("time"), tail)):
                blocked = True
            elif scope and (not ended or last.get("outcome") != "succeeded"):
                scope.interrupted = True
        return blocked

    async def _active(self):
        active = (await self.call("GET", "/api/session/active"))["data"]
        if active:
            self.job_watch.reset(active)
        return active

    async def busy(self):
        """Native ownership, durable inboxes and jobs are the source of truth."""
        with self.job_watch.probing():
            return await self._busy()

    async def _busy(self):
        if await self._active():
            return True
        jobs = await self.list_jobs()
        self.job_watch.refresh(jobs)
        if await self._jobs_block(jobs):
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
        if await self._active():
            return True
        current = await self.list_jobs()
        return bool(current != jobs or (current and await self._active()) or not self.job_watch.confirmed(jobs))

    async def idle(self, sessions, *, ignore_inbox=None, scope=None):
        with self.job_watch.probing({s["id"] for s in sessions}):
            return await self._idle(sessions, ignore_inbox, scope)

    async def _idle(self, sessions, ignore_inbox, scope):
        if not sessions:
            return True
        relevant = {s["id"] for s in sessions if not scope or not scope.foreign(s["id"])}
        active = await self._active()
        if relevant.intersection(active):
            return False
        for info in sessions:
            sid = info["id"]
            if sid == ignore_inbox:
                continue
            inbox = await self.inbox(sid)
            if inbox and (not scope or any(request_owner(item.get("payload") or {}) in
                                           (None, scope.request_id) for item in inbox)):
                self.job_watch.reset({sid})
                return False
        root = sessions[0]["id"]
        listed = await self.list_jobs(root)
        jobs = [job for job in listed if not scope or scope.includes_job(job)]
        relevant.update(job.get("childSessionID") for job in jobs)
        if relevant.intersection(active):
            return False
        if jobs and await self.forms(root):
            self.job_watch.reset(relevant)
            return False
        if await self._jobs_block(jobs, scope):
            return False
        # Consumption and a newly registered job can race the first scan.
        current = await self.list_jobs(root)
        if jobs != [job for job in current if not scope or scope.includes_job(job)]:
            return False
        return not relevant.intersection(await self._active()) and self.job_watch.confirmed(jobs)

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
        owner = request_owner(timeline[0])
        tree = await self.tree(sid)
        for info in reversed(tree):
            if info["id"] != sid:
                child = await messages(self.http, info["id"], through_user=True)
                if not owner or latest_owner(child) != owner:
                    continue
            elif len(tree) > 1:
                # A different turn can start while we are joining children.
                current = await messages(self.http, sid, through_user=True)
                if next((m["id"] for m in reversed(current) if m["type"] == "user"), None) != mid:
                    return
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
