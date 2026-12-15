"""Backend contract fixtures. Only this module knows how to stimulate each engine.

The reference driver is a test double, NOT a production backend. Contract tests
exercise real Adapter HTTP, SQLite and orchestration with both implementations.
"""

import copy
import time

import httpx
from support import FakeNative

from agent_adapter.drivers.base import Observation, SessionChanges
from agent_adapter.drivers.opencode.driver import OpenCodeDriver
from agent_adapter.server import create_app
from agent_backend.adapter_client import AdapterClient
from agent_backend.config import BucketConfig
from agent_backend.models import Identity, Result, Submit, digest
from agent_backend.protocol import (
    AgentEvent,
    ProtocolError,
    SessionArchive,
    SessionInfo,
    SessionSpec,
)

REQUIRED = ("sessions", "requests", "cancel", "snapshots", "events", "recovery")


class ReferenceDriver:
    capabilities = {
        **dict.fromkeys(REQUIRED, True),
        "archive_formats": ["reference-v1"],
        "resources": True,
        "request_model": True,
    }

    def __init__(self, config, token="callback"):
        self.config = config
        self.changes = SessionChanges()
        self.sessions, self.inputs, self.outputs = {}, {}, {}
        self.cancellations, self.calls = [], []
        self.available, self.active = True, False

    async def start(self):
        self.calls.append("start")

    async def close(self):
        self.calls.append("close")

    async def ready(self):
        return self.available

    async def busy(self):
        return self.active

    async def session(self, sid):
        if sid not in self.sessions:
            raise ProtocolError("SESSION_NOT_FOUND", "session not found", 404)
        return self.sessions[sid].model_copy(deep=True)

    async def ensure_session(self, sid, spec):
        if (
            sid in self.sessions
            and self.sessions[sid].model_dump(exclude={"id", "title"}) != spec.model_dump()
        ):
            raise PermissionError("session scope changed")
        self.sessions.setdefault(sid, SessionInfo(id=sid, **spec.model_dump()))
        return await self.session(sid)

    def prepare(self, submit):
        return {"ticket": digest(submit.request_id)}

    async def submit(self, submit, checkpoint):
        self.inputs.setdefault(checkpoint["ticket"], submit.model_copy(deep=True))
        self.active = True

    async def cancel(self, checkpoint):
        self.cancellations.append(checkpoint["ticket"])
        self.active = False

    async def observe(self, submit, checkpoint):
        return copy.deepcopy(self.outputs.get(submit.request_id, Observation(checkpoint)))

    async def configure(self, resources):
        self.calls.append("configure")
        self.resources = resources.model_copy(deep=True)

    async def export_session(self, sid):
        info = await self.session(sid)
        if self.active:
            raise ProtocolError("SESSION_BUSY", "pending work")
        payload = {
            "session": info.model_dump(),
            "turns": [
                s.model_dump(mode="json") for s in self.inputs.values() if s.session_id == sid
            ],
        }
        return SessionArchive(
            format="reference-v1",
            session_id=sid,
            owner=info.owner,
            digest=digest(payload),
            payload=payload,
        )

    def validate_archive(self, archive):
        if archive.format != "reference-v1" or archive.version != 1:
            raise ProtocolError("ARCHIVE_INCOMPATIBLE", "unsupported archive")

    async def verify_session(self, archive, workspace, *, missing_ok=False):
        self.validate_archive(archive)
        if missing_ok and archive.session_id not in self.sessions:
            return
        current = await self.export_session(archive.session_id)
        expected = copy.deepcopy(archive.payload)
        expected["session"]["workspace"] = workspace
        if current.payload != expected:
            raise ProtocolError("HISTORY_MISMATCH", "history differs")

    async def import_session(self, archive, workspace):
        self.validate_archive(archive)
        if archive.session_id not in self.sessions:
            self.sessions[archive.session_id] = SessionInfo(
                **{**archive.payload["session"], "workspace": workspace}
            )
            for turn in archive.payload["turns"]:
                submit = Submit.model_validate(turn)
                self.inputs[self.prepare(submit)["ticket"]] = submit
        await self.verify_session(archive, workspace)

    async def delete_session(self, archive, workspace):
        await self.verify_session(archive, workspace, missing_ok=True)
        self.sessions.pop(archive.session_id, None)
        self.inputs = {k: s for k, s in self.inputs.items() if s.session_id != archive.session_id}


def bucket_config(root):
    private = root / "common/web/config"
    private.mkdir(parents=True, exist_ok=True)
    (private / "opencode-server.json").write_text("{}", encoding="utf-8")
    return BucketConfig(
        bucket_id="contract",
        frontend_id="web",
        state_root=root / "state",
        workspace_root=root / "users",
        common_root=root / "common",
        adapter={
            "context_root": root / "context",
            "resources_file": private / "agent-resources.json",
        },
    )


class Harness(AdapterClient):
    def __init__(self, config, kind="reference", *, driver=None):
        self.kind, self.config = kind, config
        self.native = FakeNative() if kind == "opencode" else None
        self.driver = driver or (
            OpenCodeDriver(config, "callback", native=self.native)
            if self.native
            else ReferenceDriver(config)
        )
        self.app = create_app(config, "test-token", driver=self.driver)
        self.service = self.app.state.service
        self.service.watch = lambda rid: None  # Deterministic: tick explicitly, never sleep.
        super().__init__(
            {"url": "http://adapter", "token": "test-token"},
            transport=httpx.ASGITransport(app=self.app),
        )

    def spec(self, user="alice", chat="chat"):
        identity = Identity(frontend_id="web", user_id=user)
        return SessionSpec(
            owner={**identity.model_dump(), "identity_id": identity.identity_id, "chat_id": chat},
            workspace=str(self.config.workspace_root / "web" / user),
        )

    async def enqueue(self, rid="r", sid="ses_contract", **changes):
        spec = self.spec()
        await self.create_session(sid, spec.workspace, spec.owner)
        submit = Submit(
            request_id=rid,
            session_id=sid,
            identity=Identity(frontend_id="web", user_id="alice"),
            chat_id="chat",
            content="hello",
            deadline_at=time.time() + 120,
        )
        value = submit.model_copy(update=changes).model_dump(mode="json")
        await self.submit(value)
        return value

    def answer(self, rid="r", text="契约测试完成", *, idle=True, error=None):
        row = self.service.record(rid)
        if self.native:
            self.native.answer(
                row,
                text=text,
                idle=idle,
                error={"type": "provider", "message": error} if error else None,
                title="Contract title",
            )
        else:
            sid = row["submit"]["session_id"]
            self.driver.active = not idle
            self.driver.sessions[sid].title = "Contract title"
            event = AgentEvent(
                id=f"event-{rid}",
                type="session.status",
                properties={"sessionID": sid, "status": {"type": "idle" if idle else "busy"}},
            )
            self.driver.outputs[rid] = Observation(
                checkpoint=row["checkpoint"],
                events=[AgentEvent(id=f"session-{rid}", type="session.updated",
                    properties={"info": {"id": sid, "title": "Contract title"}}), event],
                result=Result(
                    request_id=rid,
                    status="failed" if error else "completed",
                    content=text,
                    error=error,
                    usage={"input_tokens": 12, "output_tokens": 4},
                )
                if idle
                else None,
            )

    def set_busy(self, value):
        if self.native:
            self.native.active = value
        else:
            self.driver.active = value

    async def restart_adapter(self):
        """Recreate HTTP and durable state; the simulated engine keeps its history."""
        await self.http.aclose()
        self.service.db.close()
        self.app = create_app(self.config, "test-token", driver=self.driver)
        self.service = self.app.state.service
        self.service.watch = lambda rid: None
        AdapterClient.__init__(
            self,
            {"url": "http://adapter", "token": "test-token"},
            transport=httpx.ASGITransport(app=self.app),
        )

    async def close(self):
        await super().close()
        await self.service.close()


FACTORIES = {
    "reference": lambda config: Harness(config),
    "opencode": lambda config: Harness(config, "opencode"),
}
