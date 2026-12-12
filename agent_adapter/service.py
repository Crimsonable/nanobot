"""Durable, backend-independent execution and event ownership for one bucket."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from weakref import WeakValueDictionary

from agent_backend.cancellation import pending_cancellation, record_cancellation, request_closed
from agent_backend.journal import Journal
from agent_backend.logging_config import request_stage
from agent_backend.models import Attachment, ExecutionStatus, Identity, Result, Submit, digest
from agent_backend.protocol import (
    EVENT_PROFILE,
    PROTOCOL_VERSION,
    CancelRequest,
    ProtocolError,
    RequestSnapshot,
    Resources,
)
from agent_backend.request_model import RequestModelStore
from agent_backend.workspace_access import check_project_directory
from agent_backend.workspaces import workspace_path

log = logging.getLogger(__name__)
EVENT_PAGE_SIZE = 256
HEARTBEAT_SECONDS = 15
RECONCILE_SECONDS = 10


class AdapterService:
    def __init__(self, config, driver, *, report_result=None):
        self.config, self.driver = config, driver
        self.report_result = report_result
        self.db = Journal(config.state_root / "adapter.sqlite")
        self.models = RequestModelStore(config.state_root)
        self.locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.tasks = {}
        self.event_waiters: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()
        self.resource_task = None
        self.db.db.execute("""CREATE TABLE IF NOT EXISTS adapter_events (
            request_id TEXT NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(request_id,seq))""")
        self.db.db.execute("CREATE INDEX IF NOT EXISTS adapter_events_by_name ON adapter_events(request_id,name,seq)")
        # Preserve existing payloads and replay cursors when upgrading the public event name.
        self.db.db.execute("UPDATE adapter_events SET name='adapter.event' WHERE name='opencode.event'")

    def last_sequence(self, rid):
        return self.db.db.execute("SELECT COALESCE(MAX(seq),0) FROM adapter_events WHERE request_id=?", (rid,)).fetchone()[0]

    def append(self, rid, name, data):
        sequence = self.last_sequence(rid) + 1
        self.db.db.execute("INSERT INTO adapter_events VALUES (?,?,?,?)",
            (rid, sequence, name, json.dumps(data, ensure_ascii=False)))
        changed = self.event_waiters.pop(rid, None)
        if changed is not None:
            changed.set()
        return sequence

    def latest_event_data(self, rid, name):
        event = self.db.db.execute(
            "SELECT data FROM adapter_events WHERE request_id=? AND name=? ORDER BY seq DESC LIMIT 1",
            (rid, name)).fetchone()
        return json.loads(event[0]) if event else None

    def record(self, rid):
        row = self.db.get("request", rid)
        if row is None:
            raise ProtocolError("REQUEST_NOT_FOUND", "request not found", 404)
        return row

    def artifact_request(self, rid, root_session):
        row = self.record(rid)
        if root_session != row["submit"]["session_id"]:
            raise PermissionError("attachment session mismatch")
        if request_closed(row):
            raise ProtocolError("REQUEST_CLOSED", "request no longer accepts attachments")
        return row

    async def register_artifact(self, rid, root_session, attachment: Attachment):
        """Retain the successful receipt for the final result, and return it to the tool."""
        value = attachment.model_dump(mode="json")
        async with self.locks.setdefault(rid, asyncio.Lock()):
            row = self.artifact_request(rid, root_session)
            artifacts = {a["attachment_id"]: a for a in row.get("artifacts", [])}
            if artifacts.get(attachment.attachment_id) != value:
                artifacts[attachment.attachment_id] = value
                self.db.put("request", rid, {**row, "artifacts": list(artifacts.values())})
        return value

    def snapshot(self, rid):
        row = self.record(rid)
        # Older requests kept the title on the request before adapter.session events existed.
        session = self.latest_event_data(rid, "adapter.session")
        return RequestSnapshot(request_id=rid, session_id=row["submit"]["session_id"], status=row["status"],
            session_title=(row if session is None else session).get("session_title"),
            result=row.get("result"),
            last_sequence=self.last_sequence(rid)).model_dump(mode="json")

    def _replay_page(self, rid, after):
        row = self.record(rid)
        events = self.db.db.execute("""SELECT seq, name, data FROM adapter_events
            WHERE request_id=? AND seq>? ORDER BY seq LIMIT ?""", (rid, after, EVENT_PAGE_SIZE)).fetchall()
        return events, row.get("first_text_sequence"), bool(row.get("result"))

    def events(self, rid, after):
        page, _, _ = self._replay_page(rid, after)
        return [{"sequence": seq, "event": name, "data": json.loads(data)}
                for seq, name, data in page]

    async def stream_events(self, rid, cursor, *, initial):
        loop = asyncio.get_running_loop()
        next_ping = loop.time() + HEARTBEAT_SECONDS
        while True:
            # Subscribe before reading. A write during a slow send wakes every reader of this page.
            changed = self.event_waiters.setdefault(rid, asyncio.Event())
            page, first_text, finished = self._replay_page(rid, cursor)
            for cursor, name, data in page:
                if initial and cursor == first_text:
                    request_stage(rid, "stream_first_text", sequence=cursor)
                if initial and name == "adapter.result":
                    request_stage(rid, "stream_result", status=json.loads(data)["status"])
                # append() persists each payload as single-line SSE-ready JSON.
                yield f"id: {cursor}\nevent: {name}\ndata: {data}\n\n"
            if finished and (len(page) < EVENT_PAGE_SIZE or page[-1]["name"] == "adapter.result"):
                return
            if len(page) == EVENT_PAGE_SIZE:
                await asyncio.sleep(0)  # Let other requests run between buffered pages.
                continue
            while not changed.is_set():
                try:
                    async with asyncio.timeout_at(next_ping):
                        await changed.wait()
                except TimeoutError:
                    yield ": ping\n\n"
                    next_ping = loop.time() + HEARTBEAT_SECONDS

    async def check_scope(self, spec):
        owner = spec.owner
        identity = Identity(frontend_id=owner.get("frontend_id", ""), user_id=owner.get("user_id", ""))
        if (identity.frontend_id != self.config.frontend_id or owner.get("identity_id") != identity.identity_id
                or not owner.get("chat_id") or (self.config.owner and identity != self.config.owner)):
            raise PermissionError("session owner does not belong to this bucket")
        expected = workspace_path(self.config.workspace_root, identity)
        path = Path(spec.workspace)
        if not path.is_absolute() or not path.is_relative_to(expected) or ".." in path.parts:
            raise PermissionError("workspace does not belong to session owner")
        if path != expected:
            await asyncio.to_thread(check_project_directory, self.config, identity, expected,
                                    path.relative_to(expected).as_posix())
        elif path.resolve() != path.absolute():
            raise PermissionError("workspace cannot contain symbolic links")

    async def ensure_session(self, sid, spec):
        async with self.session_locks.setdefault(sid, asyncio.Lock()):
            await self.check_scope(spec)
            return await self.driver.ensure_session(sid, spec)

    async def session(self, sid):
        info = await self.driver.session(sid)
        await self.check_scope(info)
        return info

    def session_pending(self, sid):
        return any(r["submit"]["session_id"] == sid for r in self.db.pending_requests())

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
                    if info.owner != submit.session_owner:
                        raise PermissionError("request/session owner mismatch")
                    # Workspace file picker paths remain relative to the owner's root in a project chat.
                    root = workspace_path(self.config.workspace_root, submit.identity)
                    if submit.attachments and Path(info.workspace) != root:
                        submit = submit.model_copy(update={"attachments": [
                            item.model_copy(update={"path": str(root / item.path)})
                            if item.path and not item.url and not Path(item.path).is_absolute() else item
                            for item in submit.attachments
                        ]})
                    # Only a model reference issued by this bucket is usable here.
                    model_ref = self.models.save(rid, request.model_override) if request.model_override else None
                    submit = submit.model_copy(update={"model_config_ref": model_ref})
                    row = {"request_id": rid, "fingerprint": fingerprint, "submit": submit.model_dump(mode="json"),
                        "status": "queued", "checkpoint": self.driver.prepare(submit), "artifacts": []}
                    row["submit"]["notify_control"] = submit.notify_control
                    self.db.put("request", rid, row)
                    request_stage(rid, "adapter_accepted", bucket_id=self.config.bucket_id)
        self.watch(rid)
        return self.snapshot(rid)

    def watch(self, rid):
        if rid not in self.tasks:
            task = asyncio.create_task(self.run(rid))
            self.tasks[rid] = task
            task.add_done_callback(lambda _: self.tasks.pop(rid, None))

    def finish(self, row, result):
        _, committed = self._commit_poll(row["request_id"], None, result)
        return committed

    @staticmethod
    def _final_result(row, result):
        attachments = [Attachment.model_validate(a) for a in row.get("artifacts", [])]
        if result.error == "EMPTY_RESULT" and attachments:
            result = result.model_copy(update={"status": "completed", "error": None})
        return result.model_copy(update={"attachments": [] if result.status == "cancelled" else attachments,
            "partial": result.partial or (result.status != "completed" and bool(attachments))})

    def _apply_observation(self, latest, observation):
        rid = latest["request_id"]
        latest["checkpoint"] = observation.checkpoint
        for event in observation.events:
            key = digest([rid, event.id])
            if not self.db.accept("agent_event", key):
                continue
            sequence = self.append(rid, "adapter.event", event.model_dump(mode="json"))
            if "first_text_sequence" not in latest and event.id == observation.first_text_event_id:
                latest["first_text_sequence"] = sequence
            if event.type not in {"session.created", "session.updated"}:
                continue
            info = event.properties["info"]
            if info.get("id") == latest["submit"]["session_id"] and info.get("title"):
                data = {"session_title": info["title"]}
                if data != self.latest_event_data(rid, "adapter.session"):
                    self.append(rid, "adapter.session", data)
        if any(event.type not in {"session.created", "session.updated", "session.deleted"}
               for event in observation.events):
            latest["status"] = "running"

    def _commit_poll(self, rid, observation, result):
        with self.db.transaction():
            latest = self.record(rid)
            if latest.get("result"):
                return latest, None
            if observation is not None:
                self._apply_observation(latest, observation)
            if result is not None:
                result = self._final_result(latest, result)
                latest.update(status=result.status, result=result.model_dump(mode="json"))
                self.append(rid, "adapter.result", latest["result"])
                # Pending rows written before notifications existed can still belong to CU.
                if self.report_result and latest["submit"].get("notify_control", True):
                    status = ExecutionStatus.model_validate(result, from_attributes=True)
                    self.db.put("pending_report", rid, status.model_dump(mode="json"))
            if observation is not None or result is not None:
                self.db.put("request", rid, latest)
        if result is not None:
            self.driver.changes.notify(latest["submit"]["session_id"])
        return latest, result

    async def _observe_execution(self, submit, row, cancel):
        rid, checkpoint = submit.request_id, row["checkpoint"]
        if cancel is not None:
            if not row.get("admission_attempted"):
                return None
            await self.driver.cancel(checkpoint)
        elif not row.get("admitted"):
            self.db.put("request", rid, {**row, "admission_attempted": True})
            await self.driver.submit(submit, checkpoint)
            if not self.db.mark_admitted(rid):
                return None
        return await self.driver.observe(submit, checkpoint)

    async def poll(self, rid, *, cancel: CancelRequest | None = None):
        async with self.locks.setdefault(rid, asyncio.Lock()):
            row = self.record(rid)
            if row.get("result"):
                return True
            submit = Submit.model_validate(row["submit"])
            if cancel is not None:
                self.driver.changes.notify(submit.session_id)
            cancel = cancel or pending_cancellation(row)
            if cancel is not None:
                cancel = record_cancellation(self.db, row, cancel)
            observation = await self._observe_execution(submit, row, cancel)
            result = observation.result if observation else None
            if cancel is not None:
                outcome = cancel.outcome(rid).model_dump()
                if result is None:
                    result = Result(**outcome)
                else:
                    result = result.model_copy(update={**outcome, "partial": bool(result.content)})
            latest, result = self._commit_poll(rid, observation, result)
            if "first_text_sequence" in latest and "first_text_sequence" not in row:
                request_stage(rid, "first_text_committed", sequence=latest["first_text_sequence"])
            if result is not None:
                request_stage(rid, "adapter_terminal", status=result.status)
            return bool(latest.get("result"))

    async def run(self, rid):
        submit = self.record(rid)["submit"]
        with self.driver.changes.listen(submit["session_id"]) as changed:
            while True:
                changed.clear()  # Arm before observing so concurrent native events are retained.
                try:
                    if await self.poll(rid):
                        break
                except Exception:
                    log.warning("adapter request recovery pending request_id=%s", rid, exc_info=True)
                    await asyncio.sleep(0.5)
                    continue
                deadline = submit.get("deadline_at")
                try:
                    # Native lifecycle notifications may be lost during a restart or reconnect.
                    async with asyncio.timeout(min(RECONCILE_SECONDS,
                            max(0, deadline - time.time()) if deadline is not None else RECONCILE_SECONDS)):
                        await changed.wait()
                except TimeoutError:
                    pass
        delay = 1
        while self.report_result and (report := self.db.get("pending_report", rid)):
            try:
                await self.report_result(report)
                self.db.delete("pending_report", rid)
            except Exception:
                log.warning("terminal notification pending request_id=%s", rid, exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def cancel(self, rid, expired=False):
        await self.poll(rid, cancel=CancelRequest(expired=expired))
        return self.snapshot(rid)

    async def status(self):
        busy = await self.driver.busy()
        pending = self.db.pending_requests()
        # Before durable native admission, Adapter still owns the handoff.
        admitting = any(not row.get("admitted") for row in pending)
        return {"protocol_version": PROTOCOL_VERSION, "event_profile": EVENT_PROFILE,
            "busy": bool(admitting or busy), "pending_requests": len(pending)}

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
        for row in self.db.pending_requests():
            self.watch(row["request_id"])
        if self.report_result:
            for report in self.db.records("pending_report"):
                self.watch(report["request_id"])

    async def close(self):
        tasks = list(self.tasks.values()) + ([self.resource_task] if self.resource_task else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.driver.close()
        self.db.close()
