"""The only execution transport used by CU and Gateway."""
from urllib.parse import quote

import httpx

from agent_backend.protocol import PROTOCOL_VERSION, EventFrame, RequestSnapshot
from agent_backend.workspace_models import WorkspaceError


def segment(value):
    return quote(str(value), safe="")


def _checked_snapshot(request_id, value) -> RequestSnapshot:
    snapshot = RequestSnapshot.model_validate(value)
    if snapshot.request_id != request_id or (snapshot.result and snapshot.result.request_id != request_id):
        raise httpx.RemoteProtocolError("adapter snapshot request ID mismatch")
    return snapshot


class AdapterClient:
    def __init__(self, endpoint, *, transport=None):
        self.http = httpx.AsyncClient(base_url=endpoint["url"],
            headers={"Authorization": "Bearer " + endpoint["token"]},
            timeout=180, trust_env=False, transport=transport)

    async def call(self, method, path, **kwargs):
        response = await self.http.request(method, "/v1" + path, **kwargs)
        if response.is_error and response.headers.get("content-type", "").startswith("application/json"):
            try:
                body = response.json()
            except ValueError:
                response.raise_for_status()
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict) and error.get("code") == "PROJECT_DIRECTORY":
                # A missing project is distinct from a missing native session, including during migration.
                raise WorkspaceError("PROJECT_DIRECTORY", error["message"], response.status_code,
                                     retryable=error.get("retryable", False))
        response.raise_for_status()
        return response.json() if response.content else None

    async def close(self):
        await self.http.aclose()

    async def ready(self):
        value = await self.call("GET", "/health")
        if value["protocol_version"] != PROTOCOL_VERSION:
            raise RuntimeError("unsupported Agent Adapter protocol version")
        return value["ready"]

    async def status(self):
        return await self.call("GET", "/status")

    async def capabilities(self):
        return await self.call("GET", "/capabilities")

    async def configure(self, resources):
        return await self.call("PUT", "/configuration", json=resources)

    async def session(self, sid):
        return await self.call("GET", "/sessions/" + segment(sid))

    async def create_session(self, sid, workspace, owner):
        return await self.call("PUT", "/sessions/" + segment(sid),
                               json={"workspace": str(workspace), "owner": owner})

    async def submit(self, submit, model=None):
        return await self.call("PUT", "/requests/" + segment(submit["request_id"]),
                               json={"submit": submit, "model_config": model})

    async def snapshot(self, rid) -> RequestSnapshot:
        return _checked_snapshot(rid, await self.call("GET", "/requests/" + segment(rid)))

    async def request(self, rid):
        return (await self.snapshot(rid)).model_dump(mode="json")

    async def cancel(self, rid, *, expired=False):
        return await self.call("POST", "/requests/" + segment(rid) + "/cancel", json={"expired": expired})

    async def cancel_snapshot(self, rid, *, expired=False) -> RequestSnapshot:
        return _checked_snapshot(rid, await self.cancel(rid, expired=expired))

    async def events(self, rid, after=0):
        value = await self.call("GET", "/requests/" + segment(rid) + "/events", params={"after": after})
        value["events"] = [EventFrame.model_validate(frame).model_dump(mode="json") for frame in value["events"]]
        return value

    async def export_session(self, sid):
        return await self.call("POST", "/sessions/" + segment(sid) + "/export")

    async def import_session(self, archive, workspace):
        return await self.call("POST", "/sessions/" + segment(archive["session_id"]) + "/import",
                               json={"archive": archive, "workspace": str(workspace)})

    async def verify_session(self, archive, workspace):
        return await self.call("POST", "/sessions/" + segment(archive["session_id"]) + "/verify",
                               json={"archive": archive, "workspace": str(workspace)})

    async def delete_session(self, archive, workspace):
        return await self.call("POST", "/sessions/" + segment(archive["session_id"]) + "/delete",
                               json={"archive": archive, "workspace": str(workspace)})
