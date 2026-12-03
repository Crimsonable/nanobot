"""Business session catalog and opaque transfers through the Agent protocol."""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx

from agent_backend.config import ControlConfig
from agent_backend.journal import Journal
from agent_backend.models import ExecutionStatus, Submit, uid
from agent_backend.session_history import SessionBusyError
from agent_backend.protocol import SessionArchive



class SessionManager:
    def __init__(self, config: ControlConfig, db: Journal, pool):
        self.config, self.db, self.pool = config, db, pool

    def record(self, submit: Submit, bucket_id: str, session_id: str, *, provisioned=True) -> None:
        self.db.put("session", submit.session_key, {"identity": submit.identity.model_dump(),
            "chat_id": submit.chat_id, "session_id": session_id, "bucket_id": bucket_id, "provisioned": provisioned})

    def finish(self, row: dict, result: ExecutionStatus) -> str:
        self.db.put("request", result.request_id, {**row, "status": result.status,
                    "result": result.model_dump(mode="json")})
        return Submit.model_validate(row["submit"]).session_key

    def interrupt_requests(self, bucket_id: str) -> set[str]:
        released = set()
        for row in self.db.records("request"):
            if row["bucket_id"] == bucket_id and not row.get("result"):
                released.add(self.finish(row, ExecutionStatus(request_id=row["request_id"],
                    status="failed", error="BUCKET_MISSING_EXECUTION_INTERRUPTED")))
        return released

    async def prepare(self, submit: Submit, target_bucket: str, workspace: Path) -> str:
        catalog = self.db.get("session", submit.session_key)
        existing = catalog is not None
        if catalog is None:
            # Persist the ID before HTTP creation. A lost reply cannot orphan another session.
            self.record(submit, target_bucket, uid("ses_"), provisioned=False)
            catalog = self.db.get("session", submit.session_key)
        if catalog["identity"] != submit.identity.model_dump() or catalog["chat_id"] != submit.chat_id:
            raise PermissionError("session catalog ownership mismatch")
        session_id, source_bucket = catalog["session_id"], catalog["bucket_id"]
        owner = {**submit.identity.model_dump(), "identity_id": submit.identity.identity_id,
                 "chat_id": submit.chat_id}
        movement = self.db.get("migration", submit.session_key)
        if existing and not movement:
            if source_bucket != target_bucket:
                await self.pool.ready(source_bucket, recover=True)
            source = await self.pool.client(source_bucket)
            try:
                info = await source.session(session_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                if catalog["provisioned"]:
                    raise RuntimeError("persisted session history is missing") from exc
                self.record(submit, target_bucket, session_id, provisioned=False)
                catalog = self.db.get("session", submit.session_key)
                source_bucket = target_bucket
            else:
                if info["owner"] != owner:
                    raise PermissionError("session owner mismatch")
        if source_bucket != target_bucket or movement:
            await self.transfer(submit, catalog, target_bucket, workspace, movement)
        client = await self.pool.client(target_bucket)
        await client.create_session(session_id, workspace, owner)
        self.record(submit, target_bucket, session_id)
        return session_id

    async def transfer(self, submit, catalog, target_bucket, workspace, movement):
        source_bucket, session_id = catalog["bucket_id"], catalog["session_id"]
        if movement is None:
            movement = {"source": source_bucket, "target": target_bucket, "step": "export"}
            self.db.put("migration", submit.session_key, movement)
        if movement["source"] != source_bucket or movement["target"] != target_bucket:
            raise RuntimeError("resume the recorded migration target before placing new work")
        for bucket_id in (source_bucket, target_bucket):
            self.pool.check_owner(self.db.get("bucket", bucket_id), submit.identity)
        path = self.config.state_root / "session-transfers" / (submit.session_key + ".json")
        with self.pool.hold(source_bucket), self.pool.hold(target_bucket):
            await self.pool.ready(source_bucket, recover=True)
            await self.pool.ready(target_bucket, recover=True)
            source, target = await self.pool.client(source_bucket), await self.pool.client(target_bucket)
            if movement["step"] == "export":
                pending = any(not r.get("output_collected") and Submit.model_validate(r["submit"]).session_key == submit.session_key
                              for r in self.db.records("request"))
                if pending:
                    self.db.delete("migration", submit.session_key)
                    raise SessionBusyError(source_bucket)
                try:
                    archive = await source.export_session(session_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 409:
                        self.db.delete("migration", submit.session_key)
                        raise SessionBusyError(source_bucket) from exc
                    raise
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(".tmp")
                with temporary.open("w", encoding="utf-8") as stream:
                    json.dump(archive, stream, ensure_ascii=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.replace(path)
                movement = {**movement, "step": "import"}
                self.db.put("migration", submit.session_key, movement)
            archive = SessionArchive.model_validate_json(path.read_text(encoding="utf-8")).model_dump(mode="json")
            expected_owner = {**submit.identity.model_dump(), "identity_id": submit.identity.identity_id, "chat_id": submit.chat_id}
            if archive["session_id"] != session_id or archive["owner"] != expected_owner:
                raise PermissionError("session archive ownership mismatch")
            await target.import_session(archive, workspace)
            await target.verify_session(archive, workspace)
            if movement["step"] != "delete":
                await source.verify_session(archive, workspace)
                self.db.put("migration", submit.session_key, {**movement, "step": "delete"})
            await source.delete_session(archive, workspace)
            with self.db.transaction():
                self.record(submit, target_bucket, session_id)
                self.db.delete("migration", submit.session_key)
            path.unlink(missing_ok=True)
