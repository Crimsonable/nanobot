"""Read execution output through the Agent protocol, with call-local cursors."""
import asyncio
from urllib.parse import quote

import httpx

from agent_backend.adapter_client import AdapterClient
from agent_backend.cancellation import is_cancel_command
from agent_backend.models import BUCKET_INTERRUPTED, Result
from channel_gateway.event_stream import EventStreamProxy, forward_events


class BackendGateway:
    def __init__(self, service):
        self.service = service
        self.clients, self.client_locks = {}, {}

    async def client(self, bucket_id):
        async with self.client_locks.setdefault(bucket_id, asyncio.Lock()):
            bucket = await self.service.control.bucket(bucket_id, for_output=True)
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

    async def stream(self, row, *, initial=False):
        client = await self.client(row["bucket_id"])
        return EventStreamProxy(client.http, row["request_id"], initial=initial,
                                idle_seconds=self.service.config.limits.request_seconds)

    async def wait_result(self, row):
        rid = row["request_id"]
        idle_seconds = self.service.config.limits.request_seconds
        async with asyncio.timeout(idle_seconds) as idle:
            remote = await self.service.control.request(row["frontend_id"], rid, wait_admission=True)
            result = await self.poll(row, remote=remote)
            if result is not None:
                return result
            client = await self.client(row["bucket_id"])
            path = "/v1/requests/" + quote(rid, safe="") + "/events/stream"
            # Subscribe after the snapshot cursor. Events committed in between are replayed.
            async with client.http.stream("GET", path, params={"after": row["last_sequence"]},
                                          headers={"Accept": "text/event-stream"}, timeout=httpx.Timeout(30, read=None)) as upstream:
                upstream.raise_for_status()
                async for _ in forward_events(upstream, idle_seconds, on_progress=idle.reschedule):
                    pass
            result = await self.poll(row)
            if result is None:
                raise httpx.RemoteProtocolError("request event stream ended without a terminal result")
            return result

    async def poll(self, row, *, remote=None):
        rid = row["request_id"]
        if remote is None:
            remote = await self.service.control.request(row["frontend_id"], rid)
        row["submit"] = remote["submit"]
        row["status"] = remote["status"]
        terminal = remote.get("result")
        if remote.get("admitted") and (terminal or {}).get("error") != BUCKET_INTERRUPTED:
            client = await self.client(row["bucket_id"])
            snapshot = await client.snapshot(rid)
            row["last_sequence"] = snapshot.last_sequence
            row["session_title"] = snapshot.session_title
            result = snapshot.result
            if result is None:
                return None
        elif terminal:
            result = Result(**terminal)
            if result.status == "completed" and is_cancel_command(row["submit"]["content"]):
                result.content = "停止请求已处理。"
        else:
            return None
        row["status"] = result.status
        return result

    async def close(self):
        for _, client in self.clients.values():
            await client.close()
