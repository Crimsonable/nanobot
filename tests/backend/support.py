import asyncio
import copy
import time

import httpx

from agent_adapter.drivers.opencode.client import OpenCode
from agent_adapter.drivers.opencode.driver import OpenCodeDriver
from agent_adapter.drivers.opencode.jobs import JobWatch
from agent_adapter.server import create_app
from agent_backend.adapter_client import AdapterClient
from agent_backend.config import BucketConfig, BucketSettings
from agent_backend.models import digest


class FakeNative(OpenCode):
    version = "2.5.1"

    def __init__(self):
        self.sessions, self.history, self.inputs = {}, {}, {}
        self.deleted, self.submissions = [], []
        self.active = False
        self.working = set()
        self.inboxes = {}
        self.jobs = []
        self.job_watch = JobWatch()
        self.http = httpx.AsyncClient(
            base_url="http://native", transport=httpx.MockTransport(self.respond)
        )

    def respond(self, request):
        sid = request.url.path.split("/")[3] if len(request.url.path.split("/")) > 3 else ""
        if request.url.path.endswith("/message"):
            return httpx.Response(
                200, json={"data": list(reversed(self.history.get(sid, []))), "cursor": {}}
            )
        if request.url.path == f"/api/session/{sid}" and sid in self.sessions:
            return httpx.Response(200, json={"data": self.sessions[sid]})
        return httpx.Response(404)

    async def session(self, sid):
        if sid not in self.sessions:
            response = httpx.Response(404, request=httpx.Request("GET", "http://native/api/session/" + sid))
            response.raise_for_status()
        return self.sessions[sid]

    async def ready(self):
        return True

    async def close(self):
        await self.http.aclose()

    async def create_session(self, sid, directory, owner):
        if sid not in self.sessions:
            self.sessions[sid] = {
                "id": sid,
                "location": {"directory": str(directory)},
                "metadata": {"managed": owner},
                "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
            }
            self.history[sid] = []
        assert self.sessions[sid]["metadata"]["managed"] == owner
        return self.sessions[sid]

    async def submit(self, native, text, metadata):
        self.submissions.append(native["message_id"])
        if native["message_id"] in self.inputs:
            return
        self.inputs[native["message_id"]] = metadata
        self.working.add(native["session_id"])
        self.history[native["session_id"]].append(
            {
                "id": native["message_id"],
                "type": "user",
                "text": text,
                "metadata": {"managed": metadata},
                "time": {"created": 1000},
            }
        )

    async def tree(self, sid, **kwargs):
        if sid not in self.sessions and kwargs.get("missing_ok"):
            return []
        result = [self.sessions[sid]]
        for info in result:
            result.extend(s for s in self.sessions.values() if s.get("parentID") == info["id"])
        return copy.deepcopy(result)

    async def inbox(self, sid):
        return self.inboxes.get(sid, [])

    async def busy(self):
        return bool(self.active or self.working or any(self.inboxes.values()) or await super().busy())

    async def cancel_input(self, native):
        self.active = False
        self.working.discard(native['session_id'])
        self.inboxes[native['session_id']] = []

    async def call(self, method, path, **kwargs):
        if path.endswith("/active"):
            return {"data": dict.fromkeys(self.sessions if self.active else self.working, {})}
        if path.endswith("/job"):
            return {"data": self.jobs}
        if path.endswith("/message"):
            return {"data": self.history.get(path.split("/")[3], [])[-2:][::-1]}
        return {"data": []}

    async def export_session(self, sid):
        return copy.deepcopy({"info": self.sessions[sid], "messages": self.history[sid]})

    async def import_session(self, data, directory):
        sid = data["info"]["id"]
        if sid not in self.sessions:
            self.sessions[sid], self.history[sid] = (
                copy.deepcopy(data["info"]),
                copy.deepcopy(data["messages"]),
            )

    async def delete_session(self, sid):
        self.deleted.append(sid)
        self.sessions.pop(sid, None)
        self.history.pop(sid, None)

    def answer(self, row, text="done", *, idle=True, error=None, title="Generated conversation title"):
        sid, mid = row["submit"]["session_id"], message_id(row)
        if idle:
            self.working.discard(sid)
        if title is not None:
            self.sessions[sid].setdefault("title", title)
        before = len(self.history[sid])
        self.history[sid].append(
            {
                "id": mid + "answer",
                "type": "assistant",
                "agent": "build",
                "model": {"providerID": "test", "id": "test"},
                "content": [{"type": "text", "text": text}],
                "finish": "stop",
                "time": {"created": 1100, "completed": 1200},
                "tokens": {
                    "input": 12,
                    "output": 4,
                    "reasoning": 0,
                    "cache": {"read": 0, "write": 0},
                },
            }
        )
        if idle:
            self.history[sid].append(
                {
                    "id": mid + "idle",
                    "type": "idle",
                    "outcome": "failed" if error else "succeeded",
                    "time": {"created": 1300},
                    **({"error": error} if error else {}),
                }
            )

        # Place this response before the next queued input, matching a consumed turn.
        added = self.history[sid][before:]
        del self.history[sid][before:]
        start = next(i for i, m in enumerate(self.history[sid]) if m["id"] == mid)
        end = next((i for i in range(start + 1, len(self.history[sid]))
                    if self.history[sid][i]["type"] == "user"), len(self.history[sid]))
        self.history[sid][end:end] = added


class FakeManager:
    def __init__(self, service):
        self.service, self.created, self.scaled = service, [], []
        self.missing = set()
        self.fail_start = self.fail_stop = False
        self.natives = {}

    async def close(self):
        for native in self.natives.values():
            await native.close()

    async def exists(self, bucket_id, frontend_id):
        return bucket_id not in self.missing

    async def desired_replicas(self, bucket_id, frontend_id):
        return 1 if await self.exists(bucket_id, frontend_id) else None

    async def wait_stopped(self, bucket_id):
        pass

    async def ensure(self, bucket_id, frontend_id, password, *, allow_create=True):
        self.created.append(bucket_id)
        await asyncio.sleep(0)
        if self.fail_start:
            raise RuntimeError("Kubernetes unavailable")
        self.missing.discard(bucket_id)

    async def endpoint(self, bucket_id, frontend_id, password):
        return {"url": "http://" + bucket_id, "token": "test"}

    async def scale(self, bucket_id, replicas):
        if self.fail_stop:
            raise RuntimeError("scale failed")
        self.scaled.append((bucket_id, replicas))

    async def client(self, bucket_id):
        if bucket_id not in self.natives:
            bucket = self.service.db.get("bucket", bucket_id)
            settings = self.service.config.bucket_templates[bucket["frontend_id"]].model_dump()
            settings.update(state_root=self.service.config.state_root / "adapters" / bucket_id,
                frontend_id=bucket["frontend_id"], bucket_id=bucket_id,
                behavior=bucket["behavior"], owner=bucket["owner"])
            self.natives[bucket_id] = LocalAdapter(BucketConfig(**settings))
        return self.natives[bucket_id]


def message_id(row):
    return "msg_" + digest(row["request_id"])[:32]


class LocalAdapter(AdapterClient):
    """Use real Adapter HTTP and OpenCode driver with a deterministic native transport."""
    def __init__(self, config):
        self.native = FakeNative()
        self.driver = OpenCodeDriver(config, "callback", native=self.native)
        self.app = create_app(config, "test", driver=self.driver)
        self.service = self.app.state.service
        self.service.watch = lambda rid: None  # Tests advance the worker explicitly.
        self.http = httpx.AsyncClient(base_url="http://adapter", transport=httpx.ASGITransport(app=self.app),
            headers={"Authorization": "Bearer test"})
        self.closed = False

    def __getattr__(self, name):
        return getattr(self.native, name)

    def __setattr__(self, name, value):
        if name in {"active", "jobs"}:
            setattr(self.native, name, value)
        else:
            object.__setattr__(self, name, value)

    async def submit(self, submit, model=None):
        result = await super().submit(submit, model)
        await self.service.poll(submit["request_id"])
        return result

    async def snapshot(self, rid):
        await self.service.poll(rid)
        return await super().snapshot(rid)

    async def events(self, rid, after=0):
        await self.service.poll(rid)
        return await super().events(rid, after)

    async def close(self):
        if not self.closed:
            self.closed = True
            await self.http.aclose()
            await self.service.close()


def configure_pool(service):
    manager = FakeManager(service)
    service.pool.manager = manager
    service.pool.client = manager.client
    return manager


def register_bucket(service, bucket_id="b", frontend_id="web"):
    if not isinstance(service.pool.manager, FakeManager):
        configure_pool(service)
    service.config.bucket_templates[frontend_id] = BucketSettings(
        workspace_root=service.config.state_root / "users"
    )
    service.config.frontend_idle_ttl_seconds[frontend_id] = 0
    service.db.put(
        "bucket",
        bucket_id,
        {
            "bucket_id": bucket_id,
            "frontend_id": frontend_id,
            "behavior": "pool",
            "owner": None,
            "status": "running",
            "adapter": {"url": "http://" + bucket_id, "token": "test"},
            "password": "test",
            "last_active_at": time.time(),
        },
    )


class LocalControl:
    def __init__(self, config):
        from container_up.server import ControlService

        self.service = ControlService(config)
        register_bucket(self.service)

    async def submit(self, frontend, body):
        from agent_backend.ingress import Inbound

        return await self.service.submit(frontend, Inbound.model_validate(body))

    async def request(self, frontend, request_id, *, wait_admission=False):
        if wait_admission:
            return await self.service.wait_admission(frontend, request_id)
        return self.service.request(frontend, request_id)

    async def bucket(self, bucket_id, *, for_output=False):
        if for_output:
            return await self.service.pool.output_bucket(bucket_id)
        return self.service.pool.active_bucket(bucket_id)

    async def cancel(self, frontend, request_id):
        await self.service.cancel(request_id)
        return await self.request(frontend, request_id)

    async def close(self):
        for native in self.service.pool.manager.natives.values():
            await native.close()
        self.service.db.close()
