"""Read execution output through the Agent protocol, with call-local cursors."""
import asyncio
from urllib.parse import quote
from channel_gateway.event_stream import proxy_stream

from agent_backend.adapter_client import AdapterClient
from agent_backend.models import Result


class BackendGateway:
    def __init__(self, service):
        self.service = service
        self.clients, self.client_locks = {}, {}

    async def client(self, bucket_id):
        async with self.client_locks.setdefault(bucket_id, asyncio.Lock()):
            bucket = await self.service.control.bucket(bucket_id)
            endpoint = bucket.get("adapter")
            if not endpoint:
                raise ConnectionError("bucket adapter endpoint not registered")
            current = self.clients.get(bucket_id)
            if current is None or current[0] != endpoint:
                if current:
                    await current[1].close()
                current = endpoint, AdapterClient(endpoint)
                self.clients[bucket_id] = current
            return current[1]

    async def stream(self, row, request):
        client = await self.client(row["bucket_id"])
        return await proxy_stream(client.http,
            "/v1/requests/" + quote(row["request_id"], safe="") + "/events/stream", request)

    async def poll(self, row):
        rid = row["request_id"]
        remote = await self.service.control.request(row["frontend_id"], rid)
        row["submit"] = remote["submit"]
        row["status"] = remote["status"]
        terminal = remote.get("result")
        missing = terminal and terminal.get("error") == "BUCKET_MISSING_EXECUTION_INTERRUPTED"
        if missing or (terminal and not remote.get("admitted")):
            attachments = self.service.artifacts.attachments(rid)
            result = Result(**terminal, attachments=attachments, partial=bool(attachments))
            if row["submit"]["content"].strip().lower() == "/cancel" and result.status == "completed":
                result = result.model_copy(update={"content": "停止请求已处理。"})
            return result
        if not remote.get("admitted"):
            return None
        client = await self.client(row["bucket_id"])
        snapshot = await client.request(rid)
        row["session_title"] = snapshot.get("session_title")
        if snapshot.get("result"):
            result = Result.model_validate(snapshot["result"])
            self.service.artifacts.validate_result(row, result.attachments)
            return result
        return None

    async def close(self):
        for _, client in self.clients.values():
            await client.close()
