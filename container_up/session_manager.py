"""Business session catalog and opaque transfers through the Agent protocol."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx

from agent_backend.config import ControlConfig
from agent_backend.file_io import file_io
from agent_backend.models import (
    BUCKET_INTERRUPTED,
    ExecutionStatus,
    Submit,
    request_session_key,
    uid,
)
from agent_backend.protocol import SessionArchive
from agent_backend.session_history import SessionBusyError
from agent_backend.workspace_access import check_project_directory
from agent_backend.workspace_models import WorkspaceError
from container_up.journal import ControlJournal


def _write_archive(path: Path, archive: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(archive, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _read_archive(path: Path) -> dict:
    return SessionArchive.model_validate_json(path.read_bytes()).model_dump(mode="json")


class SessionManager:
    def __init__(self, config: ControlConfig, db: ControlJournal, pool):
        self.config, self.db, self.pool = config, db, pool

    def finish(self, row: dict, result: ExecutionStatus) -> str:
        self.db.put("request", result.request_id, {**row, "status": result.status,
                    "result": result.model_dump(mode="json")})
        return request_session_key(row)

    def interrupt_requests(self, bucket_id: str) -> set[str]:
        released = set()
        for row in self.db.pending_in_bucket(bucket_id):
            released.add(self.finish(row, ExecutionStatus(request_id=row["request_id"],
                status="failed", error=BUCKET_INTERRUPTED)))
        return released

    async def prepare(self, submit: Submit, target_bucket: str, workspace: Path,
                      project_path: str | None = None, target_endpoint: dict | None = None) -> str:
        catalog = self.db.get("session", submit.session_key)
        existing = catalog is not None
        if existing:
            if catalog["identity"] != submit.identity.model_dump() or catalog["chat_id"] != submit.chat_id:
                raise PermissionError("session catalog ownership mismatch")
            if project_path is not None and project_path != (catalog.get("project_path") or ""):
                raise WorkspaceError("PROJECT_CONFLICT", "chat_id is bound to another project directory", 409)
            if project_path is None:
                project_path = catalog.get("project_path")
        if project_path is not None:
            runtime = self.config.bucket_for(submit.identity.frontend_id)
            await asyncio.to_thread(check_project_directory, runtime, submit.identity, workspace, project_path)
            workspace = workspace / project_path
        if not existing:
            # Persist the ID before HTTP creation. A lost reply cannot orphan another session.
            catalog = {"identity": submit.identity.model_dump(), "chat_id": submit.chat_id,
                       "session_id": uid("ses_"), "bucket_id": target_bucket, "provisioned": False}
            if project_path is not None:
                catalog["project_path"] = project_path
            self.db.put("session", submit.session_key, catalog)
        session_id, source_bucket = catalog["session_id"], catalog["bucket_id"]
        owner = submit.session_owner
        movement = self.db.get("migration", submit.session_key)
        checked = {target_bucket: target_endpoint}
        if existing and not movement:
            if source_bucket != target_bucket:
                await self.pool.ready(source_bucket, recover=True)
                checked[source_bucket] = self.db.get("bucket", source_bucket)["adapter"]
            source = await self.pool.client(source_bucket)
            try:
                info = await source.session(session_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                if catalog["provisioned"]:
                    raise RuntimeError("persisted session history is missing") from exc
                catalog = {**catalog, "bucket_id": target_bucket}
                self.db.put("session", submit.session_key, catalog)
                source_bucket = target_bucket
            else:
                if info["owner"] != owner:
                    raise PermissionError("session owner mismatch")
                if Path(info["workspace"]) != workspace:
                    raise PermissionError("session project directory mismatch")
        if source_bucket != target_bucket or movement:
            await self.transfer(submit, catalog, target_bucket, workspace, movement, checked)
        client = await self.pool.client(target_bucket)
        await client.create_session(session_id, workspace, owner)
        if not catalog.get("provisioned"):
            self.db.put("session", submit.session_key, {**catalog, "bucket_id": target_bucket, "provisioned": True})
        return session_id

    async def transfer(self, submit, catalog, target_bucket, workspace, movement, checked):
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
            # Reuse only probes from this placement. A resumed migration still
            # checks its source, and a changed Pod must pass a new probe.
            for bucket_id in (source_bucket, target_bucket):
                bucket = self.db.get("bucket", bucket_id)
                if not self.pool.matches_endpoint(bucket, checked.get(bucket_id)):
                    await self.pool.ready(bucket_id, recover=True)
            source, target = await self.pool.client(source_bucket), await self.pool.client(target_bucket)
            if movement["step"] == "export":
                if self.db.session_has_pending(catalog):
                    self.db.delete("migration", submit.session_key)
                    raise SessionBusyError(source_bucket)
                try:
                    archive = await source.export_session(session_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 409:
                        self.db.delete("migration", submit.session_key)
                        raise SessionBusyError(source_bucket) from exc
                    raise
                await file_io(_write_archive, path, archive)
                movement = {**movement, "step": "import"}
                self.db.put("migration", submit.session_key, movement)
            archive = await asyncio.to_thread(_read_archive, path)
            if archive["session_id"] != session_id or archive["owner"] != submit.session_owner:
                raise PermissionError("session archive ownership mismatch")
            await target.import_session(archive, workspace)
            await target.verify_session(archive, workspace)
            if movement["step"] != "delete":
                await source.verify_session(archive, workspace)
                self.db.put("migration", submit.session_key, {**movement, "step": "delete"})
            await source.delete_session(archive, workspace)
            with self.db.transaction():
                self.db.put("session", submit.session_key, {**catalog, "bucket_id": target_bucket, "provisioned": True})
                self.db.delete("migration", submit.session_key)
            await file_io(path.unlink, missing_ok=True)
