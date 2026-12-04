"""Native details stay here; callers see only the fixed Agent protocol."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import secrets
import signal
from collections import deque
from pathlib import Path

import httpx
from pydantic import Field

from agent_backend.models import StrictModel, Submit, digest
from agent_backend.protocol import AgentEvent, ProtocolError, Resources, SessionArchive, SessionInfo
from agent_adapter.drivers.base import Observation
from agent_adapter.drivers.opencode.client import OpenCode
from agent_adapter.drivers.opencode.events import SESSION_EVENTS, part_id, session_info, translate
from agent_adapter.drivers.opencode.history import verify_history
from agent_adapter.drivers.opencode.logger import SessionLogger
from agent_adapter.drivers.opencode.reply import accumulate, result_for, snapshot_events
from agent_adapter.drivers.opencode.transport import messages, sse

log = logging.getLogger(__name__)


class OpenCodeOptions(StrictModel):
    binary: Path = Path("/opt/agent/opencode")
    port: int = Field(default=4097, ge=1024, le=65535)
    config_file: Path | None = None
    plugin_dir: Path = Path("/mnt/source/opencode_plugin")


class OpenCodeDriver:
    capabilities = {"sessions": True, "requests": True, "cancel": True, "snapshots": True,
        "events": True, "recovery": True, "session_transfer": True, "request_model": True,
        "resources": True, "artifacts": True, "subagents": True,
        "archive_formats": ["opencode-2.3.2"]}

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
        self.events = deque(maxlen=4096)
        self.resources = Resources()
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
        self.resources = resources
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
            await self.configure(self.resources)
            self.config.adapter.context_root.mkdir(parents=True, exist_ok=True)
            env = {**os.environ, **self.environment()}
            env.pop("ADAPTER_TOKEN", None)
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
                    async for event in sse(response):
                        if event["type"] != "server.connected":
                            self.events.append(event)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                log.warning("engine event stream reconnecting")
            await asyncio.sleep(1)

    async def busy(self):
        if (await self.native.call("GET", "/api/session/active"))["data"]:
            return True
        return bool((await self.native.call("GET", "/api/experimental/job"))["data"])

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

    async def cancel(self, checkpoint):
        await self.native.cancel_input(checkpoint["native"])

    async def observe(self, submit: Submit, checkpoint):
        state = copy.deepcopy(checkpoint)
        native = state["native"]
        tree = await self.native.tree(native["session_id"])
        output = Observation(checkpoint=state)
        history = await messages(self.native.http, native["session_id"], message_id=native["message_id"])
        if not history:
            return output
        boundary = next((i for i, m in enumerate(history[1:], 1) if m["type"] == "user"), len(history))
        end = next((m["time"]["created"] for m in history[boundary:] if m["type"] == "assistant"), float("inf"))
        has_next = boundary < len(history)
        history = history[:boundary]
        start = next((m["time"]["created"] for m in history if m["type"] == "assistant"), history[0]["time"]["created"])
        sessions = [info["id"] for info in tree]
        settled = has_next or (history[-1]["type"] == "idle" and await self.native.idle(tree))
        if settled:
            # Jobs can change session resources while idle() is being checked.
            # Reconcile the complete resources at the execution boundary.
            tree = await self.native.tree(native["session_id"])
            sessions = [info["id"] for info in tree]
        outcome = history[-1] if history[-1]["type"] == "idle" else None
        if has_next and not outcome:
            last = next((m for m in reversed(history) if m["type"] == "assistant"), {})
            error = last.get("error")
            outcome = {"outcome": "failed" if error else "succeeded", "error": error}
        seen = set(state.get("seen", []))
        for info in tree:
            projection = state.setdefault("projections", {}).setdefault(info["id"], {})
            # Creation commonly predates this request (or the live connection).
            # Seed all session fields so later lifecycle events remain valid.
            projection.setdefault("session", session_info(info))

        def ingest(sid, event):
            if event["id"] in seen:
                return
            projection = state.setdefault("projections", {}).setdefault(sid, {})
            projection["directory"] = tree[0]["location"]["directory"]
            output.events.extend(AgentEvent.model_validate(e) for e in translate(event, projection))
            seen.add(event["id"])
            line = self.logger.format(event, {**submit.identity.model_dump(), "chat_id": submit.chat_id})
            if line:
                self.logger.write(line)

        assistants = {m["id"] for m in history if m["type"] == "assistant"}
        for event in list(self.events):
            data = event.get("data", {})
            sid = data.get("sessionID")
            session_event = event["type"] in SESSION_EVENTS
            lower = history[0]["time"]["created"] if session_event else start
            if sid not in sessions or not lower <= event.get("created", 0) < end:
                continue
            if sid == native["session_id"] and data.get("assistantMessageID") and data["assistantMessageID"] not in assistants:
                continue
            if sid == native["session_id"] and data.get("inboxID") and data["inboxID"] != native["message_id"]:
                continue
            if not session_event and event["created"] <= state.get("snapshot_through", {}).get(sid, -1):
                continue
            projection = state.get("projections", {}).get(sid, {})
            if event["type"] in {"session.text.delta", "session.reasoning.delta"}:
                category = event["type"].split(".")[1]
                pid = part_id(f"{data['assistantMessageID']}:{category}:{data['ordinal']}")
                part = projection.get("parts", {}).get(pid)
                if not part or part.get("time", {}).get("end") is not None:
                    continue
            ingest(sid, event)
        reply = {}
        for sid in sessions:
            timeline = history if sid == native["session_id"] else [m for m in
                await messages(self.native.http, sid, since=start) if start <= m["time"]["created"] < end]
            for event in snapshot_events(sid, timeline):
                if sid == native["session_id"]:
                    accumulate(reply, event)
                ingest(sid, event)
            through = max((m["time"].get("completed", m["time"]["created"] if m["type"] == "idle" else -1)
                           for m in timeline), default=-1)
            state.setdefault("snapshot_through", {})[sid] = through
        # The same recovery rule as full message parts: publish complete session
        # resources as ordinary events. Queries only read the resulting log.
        for info in tree:
            value = session_info(info)
            projected = state["projections"][info["id"]]["session"]
            if projected["time"]["updated"] > value["time"]["updated"]:
                value = copy.deepcopy(projected)
            key = "snapshot_session_" + digest(value)
            if key not in seen:
                output.events.append(AgentEvent(id=key, type="session.updated", properties={"info": value}))
                seen.add(key)
            state["projections"][info["id"]]["session"] = value
        state["seen"] = sorted(seen)
        if has_next:
            reply["execution"] = "session.execution." + outcome["outcome"]
        if settled:
            error = outcome.get("error")
            terminal = {"request_id": submit.request_id,
                "status": {"succeeded": "completed", "failed": "failed", "interrupted": "cancelled"}[outcome["outcome"]],
                "error": error.get("message", str(error)) if isinstance(error, dict) else error}
            output.result = result_for(terminal, reply, [])
        return output

    async def export_session(self, session_id):
        tree = await self.native.tree(session_id)
        if not await self.native.idle(tree):
            raise ProtocolError("SESSION_BUSY", "session has pending work")
        payload = [await self.native.export_session(info["id"]) for info in tree]
        return SessionArchive(format="opencode-2.3.2", session_id=session_id,
            owner=self.session_info(tree[0]).owner, digest=digest(payload), payload=payload)

    def validate_archive(self, archive):
        if archive.format != "opencode-2.3.2" or archive.version != 1:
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
        if (not missing_ok and {info["id"] for info in tree} != set(expected)) or any(info["id"] not in expected for info in tree):
            raise ProtocolError("HISTORY_MISMATCH", "session tree differs from archive")
        for info in tree:
            data = copy.deepcopy(expected[info["id"]])
            data["info"]["location"] = {"directory": workspace}
            try:
                verify_history(data, await self.native.export_session(info["id"]))
            except RuntimeError as exc:
                raise ProtocolError("HISTORY_MISMATCH", "session history differs from archive") from exc

    async def import_session(self, archive, workspace):
        self.validate_archive(archive)
        tree = await self.native.tree(archive.session_id, missing_ok=True)
        if not await self.native.idle(tree):
            raise ProtocolError("SESSION_BUSY", "target has pending work")
        for original in archive.payload:
            data = copy.deepcopy(original)
            data["info"]["location"] = {"directory": workspace}
            await self.native.import_session(data, Path(workspace))
        await self.verify_session(archive, workspace)

    async def delete_session(self, archive, workspace):
        await self.verify_session(archive, workspace, missing_ok=True)
        for data in reversed(archive.payload):
            await self.native.delete_session(data["info"]["id"])
