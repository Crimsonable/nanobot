"""Consume the fixed Agent protocol; no engine messages or execution heuristics."""
import asyncio
import logging

from agent_backend.adapter_client import AdapterClient
from agent_backend.models import Result

log = logging.getLogger(__name__)


class BackendGateway:
    def __init__(self, service):
        self.service, self.db = service, service.db
        self.tasks, self.clients = {}, {}
        self.client_locks = {}

    def watch(self, rid):
        if rid not in self.tasks:
            task = asyncio.create_task(self.run(rid))
            self.tasks[rid] = task
            task.add_done_callback(lambda _: self.tasks.pop(rid, None))

    async def client(self, bucket_id):
        async with self.client_locks.setdefault(bucket_id, asyncio.Lock()):
            return await self.connect(bucket_id)

    async def connect(self, bucket_id):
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

    def remember_title(self, rid, title):
        row = self.db.get("request", rid)
        if not title or row.get("session_title") == title:
            return
        self.db.put("request", rid, {**row, "session_title": title})
        if row["input"].get("stream") and not row.get("result"):
            self.service.streams.append(rid, "gateway.session", {"request_id": rid,
                **row["submit"]["identity"], "chat_id": row["chat_id"], "session_title": title})

    async def refresh_title(self, row):
        async with asyncio.timeout(2):
            snapshot = await (await self.client(row["bucket_id"])).request(row["request_id"])
            with self.db.transaction():
                self.remember_title(row["request_id"], snapshot.get("session_title"))

    async def collect(self, rid, row, remote):
        # The CU acknowledgement follows durable Gateway output and durable bucket acknowledgement.
        if remote.get("admitted") and (remote.get("result") or {}).get("error") != "BUCKET_MISSING_EXECUTION_INTERRUPTED":
            await (await self.client(row["bucket_id"])).collected(rid)
        await self.service.control.collected(row["frontend_id"], rid,
            {key: row["result"].get(key) for key in ("request_id", "status", "error")})
        self.db.put("request", rid, {**self.db.get("request", rid), "output_collected": True})

    async def poll(self, rid):
        row = self.db.get("request", rid)
        remote = await self.service.control.request(row["frontend_id"], rid)
        if row.get("result"):
            if not row.get("output_collected"):
                await self.collect(rid, row, remote)
            return True
        self.db.put("request", rid, {**row, "submit": remote["submit"]})
        terminal = remote.get("result")
        missing = terminal and terminal.get("error") == "BUCKET_MISSING_EXECUTION_INTERRUPTED"
        if missing or (terminal and not remote.get("admitted")):
            attachments = self.service.artifacts.attachments(rid)
            result = Result(**terminal, attachments=attachments, partial=bool(attachments))
            if row["input"]["content"].strip().lower() == "/cancel" and result.status == "completed":
                result = result.model_copy(update={"content": "停止请求已处理。"})
            self.service.finish(rid, result)
            return False
        if not remote.get("admitted"):
            return False
        client = await self.client(row["bucket_id"])
        while True:
            after = self.db.get("request", rid).get("adapter_cursor", 0)
            page = await client.events(rid, after)
            with self.db.transaction():
                for frame in page["events"]:
                    if frame["sequence"] <= after:
                        continue
                    if frame["event"] == "opencode.event" and row["input"].get("stream"):
                        self.service.streams.append(rid, "opencode.event", frame["data"])
                    elif frame["event"] == "adapter.session":
                        self.remember_title(rid, frame["data"].get("session_title"))
                    after = frame["sequence"]
                self.db.put("request", rid, {**self.db.get("request", rid), "adapter_cursor": after})
            if after >= page["last_sequence"]:
                break
        snapshot = await client.request(rid)
        # A result can commit between event pagination and this snapshot.
        if snapshot["last_sequence"] > after:
            return False
        with self.db.transaction():
            self.remember_title(rid, snapshot.get("session_title"))
            if snapshot.get("result"):
                result = Result.model_validate(snapshot["result"])
                self.service.artifacts.validate_result(row, result.attachments)
                self.service.finish(rid, result)
        return False

    async def run(self, rid):
        while True:
            try:
                if await self.poll(rid):
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("adapter output pending request_id=%s", rid, exc_info=True)
            await asyncio.sleep(0.5)

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        for _, client in self.clients.values():
            await client.close()
