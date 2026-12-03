"""Durable, backend-independent execution and event ownership for one bucket."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from agent_backend.journal import Journal
from agent_backend.models import Attachment, Identity, Result, Submit, digest
from agent_backend.protocol import EVENT_PROFILE, PROTOCOL_VERSION, ProtocolError, RequestSnapshot, Resources
from agent_backend.request_model import RequestModelStore
from agent_backend.workspaces import workspace_path

log = logging.getLogger(__name__)
TITLE_WAIT_SECONDS = 5


class AdapterService:
    def __init__(self, config, driver):
        self.config, self.driver = config, driver
        self.db = Journal(config.state_root / "adapter.sqlite")
        self.models = RequestModelStore(config.state_root)
        self.locks, self.session_locks, self.tasks = {}, {}, {}
        self.resource_task = None
        self.db.db.execute("""CREATE TABLE IF NOT EXISTS adapter_events (
            request_id TEXT NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(request_id,seq))""")

    def last_sequence(self, rid):
        return self.db.db.execute("SELECT COALESCE(MAX(seq),0) FROM adapter_events WHERE request_id=?", (rid,)).fetchone()[0]

    def append(self, rid, name, data):
        self.db.db.execute("INSERT INTO adapter_events VALUES (?,?,?,?)",
            (rid, self.last_sequence(rid) + 1, name, json.dumps(data, ensure_ascii=False)))

    def record(self, rid):
        row = self.db.get("request", rid)
        if row is None:
            raise ProtocolError("REQUEST_NOT_FOUND", "request not found", 404)
        return row

    def snapshot(self, rid):
        row = self.record(rid)
        return RequestSnapshot(request_id=rid, session_id=row["submit"]["session_id"], status=row["status"],
            session_title=row.get("session_title"), result=row.get("result"),
            last_sequence=self.last_sequence(rid), collected=row.get("collected", False)).model_dump(mode="json")

    def events(self, rid, after):
        self.record(rid)
        return [{"sequence": r["seq"], "event": r["name"], "data": json.loads(r["data"])} for r in
            self.db.db.execute("SELECT * FROM adapter_events WHERE request_id=? AND seq>? ORDER BY seq LIMIT 256", (rid, after))]

    def check_scope(self, spec):
        owner = spec.owner
        identity = Identity(frontend_id=owner.get("frontend_id", ""), user_id=owner.get("user_id", ""))
        if (identity.frontend_id != self.config.frontend_id or owner.get("identity_id") != identity.identity_id
                or not owner.get("chat_id") or (self.config.owner and identity != self.config.owner)):
            raise PermissionError("session owner does not belong to this bucket")
        expected = workspace_path(self.config.workspace_root, identity)
        path = Path(spec.workspace)
        if path.absolute() != expected.absolute() or path.resolve() != path.absolute():
            raise PermissionError("workspace does not belong to session owner")

    async def ensure_session(self, sid, spec):
        self.check_scope(spec)
        async with self.session_locks.setdefault(sid, asyncio.Lock()):
            return await self.driver.ensure_session(sid, spec)

    async def session(self, sid):
        info = await self.driver.session(sid)
        self.check_scope(info)
        return info

    def session_pending(self, sid):
        return any(r["submit"]["session_id"] == sid and not r.get("collected") for r in self.db.records("request"))

    async def submit(self, rid, request):
        submit = request.submit
        if rid != submit.request_id or not submit.session_id:
            raise ValueError("request path/id or session mismatch")
        async with self.session_locks.setdefault(submit.session_id, asyncio.Lock()):
            async with self.locks.setdefault(rid, asyncio.Lock()):
                fingerprint = request.fingerprint()
                row = self.db.get("request", rid)
                if row:
                    if row["fingerprint"] != fingerprint:
                        raise ProtocolError("REQUEST_CONFLICT", "request ID already used for different input")
                else:
                    info = await self.session(submit.session_id)
                    owner = {**submit.identity.model_dump(), "identity_id": submit.identity.identity_id, "chat_id": submit.chat_id}
                    if info.owner != owner:
                        raise PermissionError("request/session owner mismatch")
                    if request.model_override:
                        submit = submit.model_copy(update={"model_config_ref": self.models.save(rid, request.model_override)})
                    else:
                        # A CU-side secret reference has no meaning inside this bucket.
                        submit = submit.model_copy(update={"model_config_ref": None})
                    row = {"request_id": rid, "fingerprint": fingerprint, "submit": submit.model_dump(mode="json"),
                        "status": "queued", "checkpoint": self.driver.prepare(submit), "artifacts": []}
                    self.db.put("request", rid, row)
        self.watch(rid)
        return self.snapshot(rid)

    def watch(self, rid):
        if rid not in self.tasks:
            task = asyncio.create_task(self.run(rid))
            self.tasks[rid] = task
            task.add_done_callback(lambda _: self.tasks.pop(rid, None))

    def finish(self, row, result):
        rid = row["request_id"]
        latest = self.record(rid)
        if latest.get("result"):
            return
        attachments = [Attachment.model_validate(a) for a in latest.get("artifacts", [])]
        if result.error == "EMPTY_RESULT" and attachments:
            result = result.model_copy(update={"status": "completed", "error": None})
        result = result.model_copy(update={"attachments": [] if result.status == "cancelled" else attachments,
            "partial": result.partial or (result.status != "completed" and bool(attachments))})
        with self.db.transaction():
            self.db.put("request", rid, {**latest, "result": result.model_dump(mode="json"), "status": result.status})
            self.append(rid, "adapter.result", result.model_dump(mode="json"))

    def save_observation(self, rid, observation):
        latest = self.record(rid)
        latest["checkpoint"] = observation.checkpoint
        if observation.title and observation.title != latest.get("session_title"):
            latest["session_title"] = observation.title
            self.append(rid, "adapter.session", {"session_title": observation.title})
        for event in observation.events:
            key = digest([rid, event.id])
            if not self.db.seen("agent_event", key):
                self.append(rid, "opencode.event", event.model_dump(mode="json"))
                self.db.accept("agent_event", key)
        if observation.events:
            latest["status"] = "running"
        self.db.put("request", rid, latest)
        return latest

    async def poll(self, rid):
        async with self.locks.setdefault(rid, asyncio.Lock()):
            row = self.record(rid)
            if row.get("result"):
                return True
            submit = Submit.model_validate(row["submit"])
            if row.get("cancel_requested") or submit.deadline_at <= time.time():
                expired = row.get("cancel_expired", not row.get("cancel_requested"))
                self.db.put("request", rid, {**row, "cancel_requested": True, "cancel_expired": expired})
                observation = None
                if row.get("admission_attempted"):
                    await self.driver.cancel(row["checkpoint"])
                    observation = await self.driver.observe(submit, row["checkpoint"])
                result = observation.result if observation and observation.result else Result(request_id=rid, status="cancelled")
                result = result.model_copy(update={"status": "failed" if expired else "cancelled",
                    "error": "REQUEST_TIMEOUT" if expired else None, "partial": bool(result.content)})
                with self.db.transaction():
                    if observation:
                        self.save_observation(rid, observation)
                    self.finish(row, result)
                return True
            if not row.get("admitted"):
                row = {**row, "admission_attempted": True}
                self.db.put("request", rid, row)
                await self.driver.submit(submit, row["checkpoint"])
                row = {**self.record(rid), "admitted": True, "status": "accepted"}
                self.db.put("request", rid, row)
            observation = await self.driver.observe(submit, row["checkpoint"])
            with self.db.transaction():
                latest = self.save_observation(rid, observation)
                if observation.result:
                    if observation.result.status == "completed" and not latest.get("session_title"):
                        until = latest.setdefault("title_wait_until", min(time.time() + TITLE_WAIT_SECONDS, submit.deadline_at - 1))
                        self.db.put("request", rid, latest)
                        if time.time() < until:
                            return False
                    self.finish(latest, observation.result)
                    return True
            return False

    async def run(self, rid):
        while True:
            try:
                if await self.poll(rid):
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("adapter request recovery pending request_id=%s", rid, exc_info=True)
            await asyncio.sleep(0.5)

    async def cancel(self, rid, expired=False):
        async with self.locks.setdefault(rid, asyncio.Lock()):
            row = self.record(rid)
            if not row.get("result"):
                self.db.put("request", rid, {**row, "cancel_requested": True,
                    "cancel_expired": row.get("cancel_expired", expired)})
        await self.poll(rid)
        return self.snapshot(rid)

    def collected(self, rid):
        row = self.record(rid)
        if not row.get("result"):
            raise ProtocolError("REQUEST_PENDING", "cannot collect an unfinished request")
        self.db.put("request", rid, {**row, "collected": True})
        return self.snapshot(rid)

    async def refresh_title(self, rid):
        row = self.record(rid)
        if not row.get("session_title"):
            try:
                info = await self.session(row["submit"]["session_id"])
                if info.title:
                    self.db.put("request", rid, {**self.record(rid), "session_title": info.title})
            except Exception:
                log.debug("late title unavailable request_id=%s", rid)
        return self.snapshot(rid)

    async def status(self):
        pending = sum(not r.get("result") for r in self.db.records("request"))
        uncollected = sum(not r.get("collected") for r in self.db.records("request"))
        busy = await self.driver.busy()
        return {"protocol_version": PROTOCOL_VERSION, "event_profile": EVENT_PROFILE,
            "busy": bool(pending or uncollected or busy), "pending_requests": pending,
            "uncollected_requests": uncollected}

    def desired_resources(self):
        override = self.db.get("configuration", "resources")
        if override is not None:
            return Resources.model_validate(override)
        path = self.config.adapter.resources_file
        return Resources.model_validate_json(path.read_text(encoding="utf-8")) if path.exists() else Resources()

    async def resources(self):
        while True:
            try:
                await self.driver.configure(self.desired_resources())
            except Exception:
                log.warning("resource configuration pending", exc_info=True)
            await asyncio.sleep(1)

    async def start(self):
        await self.driver.configure(self.desired_resources())
        await self.driver.start()
        self.resource_task = asyncio.create_task(self.resources())
        for row in self.db.records("request"):
            if not row.get("result"):
                self.watch(row["request_id"])

    async def close(self):
        tasks = list(self.tasks.values()) + ([self.resource_task] if self.resource_task else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.driver.close()
        self.db.close()
