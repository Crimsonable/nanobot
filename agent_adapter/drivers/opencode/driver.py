"""Native details stay here; callers see only the fixed Agent protocol."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import signal
import time
from pathlib import Path

import httpx
from pydantic import Field

from agent_adapter.drivers.base import Observation, SessionChanges
from agent_adapter.drivers.opencode import ARCHIVE_FORMAT
from agent_adapter.drivers.opencode.client import OpenCode
from agent_adapter.drivers.opencode.history import history_at_workspace, verify_history
from agent_adapter.drivers.opencode.jobs import TurnScope
from agent_adapter.drivers.opencode.logger import SessionLogger
from agent_adapter.drivers.opencode.observation import (
    Turn,
    project_deltas,
    project_observation,
    track_stream,
)
from agent_adapter.drivers.opencode.transport import NativeEvents, messages, sse
from agent_backend.file_io import file_io
from agent_backend.models import Result, StrictModel, Submit, digest
from agent_backend.protocol import ProtocolError, Resources, SessionArchive, SessionInfo

log = logging.getLogger(__name__)
INACTIVE_GRACE_SECONDS = 5
QUEUE_GRACE_SECONDS = 15
QUEUE_RETRY_SECONDS = 60
QUESTION_TIMEOUT_SECONDS = 60
QUESTION_TIMEOUT_MESSAGE = (
    "用户在等待期限内未回答，请根据已有信息继续处理。不要再次询问同一问题，"
    "不要将未回答视为同意。若必须由用户确认，请说明原因并结束本轮。"
)


def _is_successor(item, request_id, now):
    if item.get("type") != "user":
        return False
    managed = item.get("payload", {}).get("metadata", {}).get("managed", {})
    deadline = managed.get("deadline_at")
    return (managed.get("request_id") not in (None, "", request_id)
            and (deadline is None or deadline > now))


class OpenCodeOptions(StrictModel):
    binary: Path = Path("/opt/agent/opencode")
    port: int = Field(default=4097, ge=1024, le=65535)
    config_file: Path | None = None
    plugin_dir: Path = Path("/mnt/source/opencode_plugin")


class OpenCodeDriver:
    @property
    def capabilities(self):
        return {"sessions": True, "requests": True, "cancel": True, "snapshots": True,
            "events": True, "recovery": True, "session_transfer": True, "request_model": True,
            "resources": True, "artifacts": True, "subagents": True, "archive_formats": [ARCHIVE_FORMAT]}

    def __init__(self, config, callback_token, *, native=None):
        self.config = config
        self.options = OpenCodeOptions.model_validate(config.adapter.driver_options)
        if self.options.port == config.adapter.port:
            raise ValueError("engine and adapter ports must differ")
        if self.options.config_file is None:
            self.options.config_file = config.common_root / config.frontend_id / "config/opencode-server.json"
        self.options.config_file = Path(str(self.options.config_file).replace("{frontend_id}", config.frontend_id))
        own_config = (config.common_root / config.frontend_id / "config").absolute()
        if (not self.options.config_file.absolute().is_relative_to(own_config)
                or self.options.config_file.resolve() != self.options.config_file.absolute()):
            raise ValueError("driver configuration must belong to this frontend config directory without symbolic links")
        workspace = config.workspace_root.resolve()
        private = (self.options.config_file, self.options.plugin_dir, self.options.binary)
        if any(path.resolve().is_relative_to(workspace) for path in private):
            raise ValueError("driver files must not be inside workspace_root")
        for root in config.sandbox.readonly_roots if config.behavior == "pool" else []:
            if any(path.resolve().is_relative_to(root.resolve()) for path in private):
                raise ValueError("sandbox mounts must not expose driver files")
        self.callback_token = callback_token
        self.password = secrets.token_urlsafe(32)
        self.native = native or OpenCode({"url": f"http://127.0.0.1:{self.options.port}", "password": self.password})
        self.external_native = native is not None
        self.process = self.live_task = None
        self.events = NativeEvents()
        self.changes = SessionChanges()
        self.question_timers: dict[tuple[str, str], asyncio.TimerHandle] = {}
        self.config_hash = None
        self.logger = SessionLogger(config.logging_file)

    def environment(self):
        config = self.config
        home = config.state_root / "opencode-home"
        managed = config.model_dump(mode="json")
        # The native plugin is part of this driver and can use its private fields.
        managed["opencode"] = {**self.options.model_dump(mode="json"),
            "context_root": str(config.adapter.context_root), "config_file": str(self.effective_config)}
        managed["adapter_callback_url"] = f"http://127.0.0.1:{config.adapter.port}"
        return {"HOME": str(home), "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_DATA_HOME": str(home / "data"), "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_STATE_HOME": str(home / "state"), "OPENCODE_PASSWORD": self.password,
            "OPENCODE_CONFIG": str(self.effective_config), "OPENCODE_CONFIG_PROJECT_DISABLE": "true",
            "OPENCODE_CONFIG_CONTENT": json.dumps({"plugins": ["file://" + self.options.plugin_dir.as_posix()]}),
            "MANAGED_BUCKET": json.dumps(managed), "ADAPTER_CALLBACK_TOKEN": self.callback_token}

    @property
    def effective_config(self):
        return self.config.state_root / "opencode-runtime.json"

    async def configure(self, resources):
        await file_io(self._configure, resources)

    def _configure(self, resources):
        base = json.loads(self.options.config_file.read_text(encoding="utf-8"))
        if not isinstance(base, dict):
            raise ValueError("engine configuration must be an object")
        servers = base.setdefault("mcp", {}).setdefault("servers", {})
        for name, server in resources.mcp_servers.items():
            if server.transport == "stdio":
                servers[name] = {"type": "local", "command": server.command}
            else:
                servers[name] = {"type": "remote", "url": server.url, "oauth": False}
        if resources.skills is not None:
            base["skills"] = resources.skills
        value = digest(base)
        if value != self.config_hash:
            self.effective_config.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.effective_config.with_suffix(".tmp")
            temporary.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.effective_config)
            self.config_hash = value

    async def start(self):
        if not self.external_native:
            if self.config.behavior == "pool" and (not self.config.permissions_file or not self.config.permissions_file.is_file()):
                raise RuntimeError("pool driver requires its permissions file before starting")
            manifest = self.options.plugin_dir / "package.json"
            if not manifest.is_file():
                raise RuntimeError("managed engine plugin is not installed")
            entry = json.loads(manifest.read_text(encoding="utf-8")).get("exports", {}).get("./server")
            if not isinstance(entry, str) or not (self.options.plugin_dir / entry).is_file():
                raise RuntimeError("managed engine plugin must be built before starting")
            if self.config_hash is None:
                await self.configure(Resources())
            self.config.adapter.context_root.mkdir(parents=True, exist_ok=True)
            env = {**os.environ, **self.environment()}
            env.pop("ADAPTER_TOKEN", None)
            self.native.capture_jobs = True
            self.process = await asyncio.create_subprocess_exec(str(self.options.binary), "serve",
                "--hostname", "127.0.0.1", "--port", str(self.options.port),
                cwd=self.config.adapter.context_root, env=env, start_new_session=os.name != "nt")
        try:
            async with asyncio.timeout(120):
                while not await self.ready():
                    if self.process and self.process.returncode is not None:
                        raise RuntimeError("agent process exited during startup")
                    await asyncio.sleep(0.2)
            self.live_task = asyncio.create_task(self.live())
        except BaseException:
            await self.close()
            raise

    async def ready(self):
        if self.process and self.process.returncode is not None:
            return False
        try:
            return await self.native.ready()
        except httpx.HTTPError:
            return False

    async def close(self):
        for timer in self.question_timers.values():
            timer.cancel()
        self.question_timers.clear()
        if self.live_task:
            self.live_task.cancel()
            await asyncio.gather(self.live_task, return_exceptions=True)
        if self.process and self.process.returncode is None:
            if os.name == "nt":
                self.process.terminate()
            else:
                os.killpg(self.process.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(self.process.wait(), 10)
            except (TimeoutError, asyncio.CancelledError) as exc:
                if os.name == "nt":
                    self.process.kill()
                else:
                    os.killpg(self.process.pid, signal.SIGKILL)
                await self.process.wait()
                if isinstance(exc, asyncio.CancelledError):
                    raise
        await self.native.close()

    async def live(self):
        while True:
            try:
                async with self.native.http.stream("GET", "/api/event", timeout=httpx.Timeout(30, read=45)) as response:
                    connected = False
                    async for event in sse(response):
                        if not connected:
                            self.events.invalidate()
                            self.changes.notify()  # Reconcile durable history across a stream gap.
                            connected = True
                        if event["type"] in {"server.connected", "server.heartbeat"}:
                            continue
                        data = event.get("data") or {}
                        if event["type"] == "form.created":
                            # V2 nests the owner in the form instead of the event envelope.
                            data["sessionID"] = data["form"].get("sessionID")
                        elif event["type"] in {"form.replied", "form.cancelled"}:
                            if timer := self.question_timers.pop((data.get("sessionID"), data["id"]), None):
                                timer.cancel()
                        self.events.append(event)
                        # A new child may not be part of its parent's last observed tree yet.
                        session = data.get("parentID") if event["type"] == "session.created" else data.get("sessionID")
                        if session:
                            self.native.job_watch.reset({session})
                        self.changes.notify(session)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                log.warning("engine event stream reconnecting")
            self.events.invalidate()
            await asyncio.sleep(1)

    async def busy(self):
        return await self.native.busy()

    @staticmethod
    def session_info(info):
        return SessionInfo(id=info["id"], owner=info.get("metadata", {}).get("managed", {}),
            workspace=info["location"]["directory"], title=info.get("title"))

    async def session(self, session_id):
        return self.session_info(await self.native.session(session_id))

    async def ensure_session(self, session_id, spec):
        return self.session_info(await self.native.create_session(session_id, Path(spec.workspace), spec.owner))

    def prepare(self, submit):
        return {"native": {"session_id": submit.session_id,
            "message_id": "msg_" + digest(submit.request_id)[:32]}}

    async def submit(self, submit, checkpoint):
        metadata = {"request_id": submit.request_id, "deadline_at": submit.deadline_at}
        if submit.model_config_ref:
            metadata["model_config_ref"] = submit.model_config_ref
        text = submit.content
        if submit.attachments:
            text += "\n\nAttachments:\n" + "\n".join(f"{a.filename} ({a.content_type}): {a.url or a.path}" +
                (" (requires authorized access)" if a.requires_auth else "") for a in submit.attachments)
        await self.native.submit(checkpoint["native"], text, metadata)
        # Only a durably admitted successor can dismiss a pending question.
        self.changes.notify(submit.session_id)

    def _question_due(self, key):
        self.question_timers.pop(key, None)
        # A timer only wakes the observer. Recheck the turn, form and inbox before acting.
        self.changes.notify(key[0])

    async def _resolve_questions(self, submit, timelines):
        """Only act on a pending native form owned by a running tool in this turn."""
        for sid, timeline in timelines.items():
            running = {
                (msg["id"], part["id"]): part["time"]["ran"] / 1000
                for msg in timeline
                if msg["type"] == "assistant" and msg["time"].get("completed") is None
                for part in msg["content"]
                if part["type"] == "tool" and part["name"] == "question"
                and part["state"]["status"] == "running"
            }
            if not running:
                continue
            for form in await self.native.forms(sid):
                metadata = form.get("metadata") or {}
                tool = metadata.get("tool") or {}
                started = running.get((tool.get("messageID"), tool.get("id")))
                if form["sessionID"] != sid or metadata.get("kind") != "question" or started is None:
                    continue
                inbox = await self.native.inbox(submit.session_id)
                now = time.time()
                superseded = any(_is_successor(item, submit.request_id, now) for item in inbox)
                key = sid, form["id"]
                delay = started + QUESTION_TIMEOUT_SECONDS - now
                if not superseded and delay > 0:
                    if key not in self.question_timers:
                        self.question_timers[key] = asyncio.get_running_loop().call_later(
                            delay, self._question_due, key)
                    continue
                if timer := self.question_timers.pop(key, None):
                    timer.cancel()
                message = None if superseded else QUESTION_TIMEOUT_MESSAGE
                if await self.native.dismiss_question(*key, message=message):
                    log.info("question dismissed request_id=%s reason=%s", submit.request_id,
                             "new_message" if superseded else "timeout")
                    self.changes.notify(submit.session_id)

    async def cancel(self, checkpoint):
        await self.native.cancel_input(checkpoint["native"])
        self.events.invalidate()  # Cancellation must reconcile the final native outcome.

    async def _waiting(self, submit, checkpoint):
        """A queued input has no timeline. Never replay history just to wait for it."""
        native = checkpoint["native"]
        root, mid = native["session_id"], native["message_id"]
        items = await self.native.inbox(root)
        if not any(item["id"] == mid for item in items):
            checkpoint.pop("queue_idle_since", None)
            checkpoint.pop("wake_after", None)
            return False
        checkpoint.pop("inactive", None)
        head = items[0]
        managed = head.get("payload", {}).get("metadata", {}).get("managed", {})
        if (head["id"] != mid or head.get("type") != "user"
                or managed.get("request_id") != submit.request_id):
            checkpoint.pop("queue_idle_since", None)
            return True
        now = time.time()
        if now < checkpoint.get("wake_after", 0):
            return True
        tree = await self.native.tree(root)
        if not await self.native.idle(tree, ignore_inbox=root):
            checkpoint.pop("queue_idle_since", None)
            return True
        if now - checkpoint.setdefault("queue_idle_since", now) < QUEUE_GRACE_SECONDS:
            return True
        # A restart can leave a durable queue without an owner. Only steer the
        # same managed head, never re-post a prompt or preempt live work.
        current = await self.native.inbox(root)
        if (current and current[0] == head and await self.native.idle(tree, ignore_inbox=root)
                and (submit.deadline_at is None or submit.deadline_at > time.time())):
            await self.native.wake_input(root, mid)
            checkpoint["wake_after"] = time.time() + QUEUE_RETRY_SECONDS
            log.info("woke queued native input request_id=%s", submit.request_id)
        checkpoint.pop("queue_idle_since", None)
        return True

    async def observe(self, submit: Submit, checkpoint):
        if delta := project_deltas(checkpoint, self.events):
            return delta
        with self.native.job_watch.probing({submit.session_id}):
            return await self._reconcile(submit, checkpoint)

    async def _reconcile(self, submit, checkpoint):
        # Capture before the first await. Lifecycle changes during reconciliation
        # must be considered again, even if the older history did not contain them.
        cursor = self.events.cursor()
        # Queue and idle bookkeeping only replace top-level fields.
        checkpoint = checkpoint.copy()
        checkpoint.pop("stream", None)
        native = checkpoint["native"]
        root = native["session_id"]
        if "projections" not in checkpoint and await self._waiting(submit, checkpoint):
            return Observation(checkpoint=checkpoint)
        history = await messages(self.native.http, root, message_id=native["message_id"])
        if not history:
            waiting = any(item["id"] == native["message_id"] for item in await self.native.inbox(root))
            inactive = not waiting and await self.native.idle(await self.native.tree(root), ignore_inbox=root)
            expired = self._inactive(checkpoint, "missing", inactive)
            return Observation(checkpoint=checkpoint, result=Result(request_id=submit.request_id,
                status="failed", error="NATIVE_INPUT_MISSING") if expired else None)

        turn = Turn.from_history(history)
        tree = await self.native.tree(root)
        scope = TurnScope(submit.request_id, turn.messages[0]["time"]["created"])
        timelines = {root: turn.messages}
        for info in tree[1:]:
            sid = info["id"]
            child = await messages(self.native.http, sid, since=turn.start, through_user=True)
            visible = scope.timeline(sid, child, turn.start, turn.end)
            if visible or not scope.foreign(sid):
                timelines[sid] = visible
        self.changes.include_tree(root, tree)
        settled = turn.has_next
        streaming = False
        if not settled:
            # Queued later inputs do not keep a completed/interrupted turn open.
            inactive = await self.native.idle(tree, ignore_inbox=root, scope=scope)
            last = turn.messages[-1]
            explicit_end = last["type"] == "idle" or (
                last["type"] == "assistant" and last.get("error") and last["time"].get("completed") is not None)
            settled = inactive and (explicit_end or self._inactive(checkpoint, digest(turn.messages), True))
            if not inactive:
                self._inactive(checkpoint, "", False)
                streaming = True
            if settled:
                # Jobs can change session resources while idle() is being checked.
                latest = await self.native.tree(root)
                if scope.snapshot(latest) != scope.snapshot(tree):
                    return Observation(checkpoint=checkpoint)
                tree = latest

        tree = [info for info in tree if info["id"] in timelines]
        live_events = [e for e in self.events if not scope.foreign((e.get("data") or {}).get("sessionID"))]

        if not settled:
            await self._resolve_questions(submit, timelines)
        output, accepted = project_observation(submit.request_id, checkpoint, turn, tree,
                                               timelines, live_events, settled=settled)
        if settled and scope.interrupted and (output.result.status == "completed" or output.result.error == "EMPTY_RESULT"):
            output.result = output.result.model_copy(update={"status": "failed",
                "error": "NATIVE_SUBAGENT_INTERRUPTED", "partial": bool(output.result.content)})
        if streaming and not any(sid in timelines for sid, _ in self.question_timers):
            track_stream(output.checkpoint, cursor, turn, timelines)
        owner = {**submit.identity.model_dump(), "chat_id": submit.chat_id}
        for event in accepted:
            if line := self.logger.format(event, owner):
                self.logger.write(line)
        return output

    @staticmethod
    def _inactive(checkpoint, signature, inactive):
        """Require stable native inactivity before closing a turn with no end marker."""
        if not inactive:
            checkpoint.pop("inactive", None)
            return False
        now = time.time()
        previous = checkpoint.get("inactive", {})
        if previous.get("signature") != signature:
            checkpoint["inactive"] = {"signature": signature, "since": now}
            return False
        return now - previous["since"] >= INACTIVE_GRACE_SECONDS

    async def export_session(self, session_id):
        tree = await self.native.tree(session_id)
        if not await self.native.idle(tree):
            raise ProtocolError("SESSION_BUSY", "session has pending work")
        payload = [await self.native.export_session(info["id"]) for info in tree]
        return SessionArchive(format=ARCHIVE_FORMAT, session_id=session_id,
            owner=self.session_info(tree[0]).owner, digest=digest(payload), payload=payload)

    def validate_archive(self, archive):
        if archive.format not in self.capabilities["archive_formats"] or archive.version != 1:
            raise ProtocolError("ARCHIVE_INCOMPATIBLE", "unsupported session archive format")
        seen = set()
        for data in archive.payload:
            info = data["info"]
            if info["id"] in seen or (seen and info.get("parentID") not in seen):
                raise ValueError("invalid session tree")
            seen.add(info["id"])
        if (not archive.payload or archive.payload[0]["info"]["id"] != archive.session_id
                or self.session_info(archive.payload[0]["info"]).owner != archive.owner):
            raise ValueError("archive root or owner mismatch")

    async def verify_session(self, archive, workspace, *, missing_ok=False):
        self.validate_archive(archive)
        tree = await self.native.tree(archive.session_id, missing_ok=missing_ok)
        if not await self.native.idle(tree):
            raise ProtocolError("SESSION_BUSY", "session has pending work")
        expected = {data["info"]["id"]: data for data in archive.payload}
        actual_ids = {info["id"] for info in tree}
        matches = actual_ids <= expected.keys() if missing_ok else actual_ids == expected.keys()
        if not matches:
            raise ProtocolError("HISTORY_MISMATCH", "session tree differs from archive")
        for info in tree:
            data = history_at_workspace(expected[info["id"]], workspace)
            try:
                actual = await self.native.export_session(info["id"])
                await asyncio.to_thread(verify_history, data, actual)
            except RuntimeError as exc:
                raise ProtocolError("HISTORY_MISMATCH", "session history differs from archive") from exc

    async def import_session(self, archive, workspace):
        self.validate_archive(archive)
        tree = await self.native.tree(archive.session_id, missing_ok=True)
        if not await self.native.idle(tree):
            raise ProtocolError("SESSION_BUSY", "target has pending work")
        for original in archive.payload:
            await self.native.import_session(history_at_workspace(original, workspace), Path(workspace))
        await self.verify_session(archive, workspace)

    async def delete_session(self, archive, workspace):
        await self.verify_session(archive, workspace, missing_ok=True)
        for data in reversed(archive.payload):
            await self.native.delete_session(data["info"]["id"])
