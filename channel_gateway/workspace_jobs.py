"""Durable ZIP jobs and upload recovery; single Gateway writer, bounded workers."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import zipfile
from pathlib import Path

from agent_backend.models import Identity, digest, uid
from agent_backend.workspace_models import WorkspaceError
from agent_backend.workspace_storage import WorkspaceStorage, directory_identity, version


class WorkspaceJobs:
    def __init__(self, service):
        self.service = service
        self.slots = asyncio.Semaphore(service.settings.archive_workers)
        self.tasks = {}
        self.sweeper = None

    @property
    def db(self):
        return self.service.db

    def check_limits(self, entries):
        settings = self.service.settings
        files = [e for e in entries if e["type"] == "file"]
        size = sum(e["size_bytes"] for e in files)
        details = {
            "size_bytes": size,
            "file_count": len(files),
            "entry_count": len(entries) + 1,
            "max_size_bytes": settings.archive_bytes,
            "max_files": settings.archive_files,
            "max_entries": settings.archive_entries,
        }
        if (
            size > settings.archive_bytes
            or len(files) > settings.archive_files
            or len(entries) + 1 > settings.archive_entries
        ):
            raise WorkspaceError("ARCHIVE_LIMIT", "directory exceeds ZIP limits", 413, **details)
        return details

    def view(self, row):
        return {k: v for k, v in row.items() if not k.startswith("_")}

    async def create(self, identity, body):
        storage = await self.service.context(identity)
        rel = storage.decode(body.directory_id)
        root, entries = await self.service.io(storage.scan, rel)
        details = self.check_limits(entries)
        key = uid("zip_")
        row = {
            "archive_id": key,
            "identity": identity.model_dump(),
            "status": "queued",
            "filename": root["name"] + ".zip",
            "source_size_bytes": details["size_bytes"],
            "file_count": details["file_count"],
            "entry_count": details["entry_count"],
            "expires_at": time.time() + self.service.settings.task_ttl_seconds,
            "_relative_path": rel,
            "_root_identity": directory_identity(await self.service.io(storage.info, rel)),
        }
        # Reserve a conservative bound including ZIP headers before accepting work.
        reservation = 2 * details["size_bytes"] + details["entry_count"] * 1024 + 65536
        row["_reservation"] = reservation
        with self.db.transaction():
            self.service.reserve_spool(reservation, key)
            self.db.put("workspace_archive", key, row)
        self.schedule(key)
        return self.view(row)

    def schedule(self, key):
        if key not in self.tasks:
            task = asyncio.create_task(self.run(key))
            self.tasks[key] = task
            task.add_done_callback(lambda _: self.tasks.pop(key, None))

    def build(self, storage, row, path):
        deadline = time.monotonic() + self.service.settings.operation_seconds
        root, entries = storage.scan(row["_relative_path"])
        self.check_limits(entries)
        before = digest([root, entries])
        prefix = root["name"]
        base = row["_relative_path"]
        written = 0
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            archive.writestr(prefix + "/", b"")
            for entry in entries:
                if time.monotonic() > deadline:
                    raise WorkspaceError(
                        "ARCHIVE_TIMEOUT", "ZIP creation timed out", 503, retryable=True
                    )
                rel = entry["relative_path"]
                name = prefix + "/" + (rel[len(base) + 1 :] if base else rel)
                if entry["type"] == "directory":
                    archive.writestr(name + "/", b"")
                    continue
                source, info = storage.open_file(rel)
                with source, archive.open(name, "w", force_zip64=True) as target:
                    if version(info) != entry["version"]:
                        raise WorkspaceError(
                            "SOURCE_CHANGED", "file changed before ZIP read", 409, retryable=True
                        )
                    while chunk := source.read(256 * 1024):
                        written += len(chunk)
                        if written > self.service.settings.archive_bytes:
                            raise WorkspaceError(
                                "ARCHIVE_LIMIT", "source grew beyond ZIP byte limit", 413
                            )
                        if time.monotonic() > deadline:
                            raise WorkspaceError(
                                "ARCHIVE_TIMEOUT", "ZIP creation timed out", 503, retryable=True
                            )
                        target.write(chunk)
                        if archive.fp.tell() > row["_reservation"]:
                            raise WorkspaceError(
                                "SPOOL_FULL", "ZIP exceeded temporary storage reservation", 503
                            )
                    if version(info) != version(os.fstat(source.fileno())):
                        raise WorkspaceError(
                            "SOURCE_CHANGED", "file changed while making ZIP", 409, retryable=True
                        )
        if before != digest(list(storage.scan(base))):
            raise WorkspaceError(
                "SOURCE_CHANGED", "directory changed while making ZIP", 409, retryable=True
            )
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        return {"size_bytes": path.stat().st_size, "sha256": checksum}

    async def run(self, key):
        path = None
        async with self.slots:
            row = self.db.get("workspace_archive", key)
            try:
                identity = Identity.model_validate(row["identity"])
                self.service.task("workspace_archive", identity, key)
                storage = await self.service.context(identity)
                await self.service.io(storage.guard, row["_relative_path"], row["_root_identity"])
                row["status"] = "running"
                self.db.put("workspace_archive", key, row)
                path = (await self.service.io(self.service.spool, identity)) / (key + ".zip")
                result = await self.service.io(self.build, storage, row, path)
                row.update(status="succeeded", **result)
                row["_path"] = str(path)
                self.db.put("workspace_archive", key, row)
                self.db.put("workspace_spool", key, {"reserved": result["size_bytes"]})
            except Exception as exc:
                error = (
                    exc
                    if isinstance(exc, WorkspaceError)
                    else WorkspaceError(
                        "ARCHIVE_FAILED", "ZIP creation failed", 503, retryable=True
                    )
                )
                row.update(status="failed", error=error.body)
                self.db.put("workspace_archive", key, row)
                if path:
                    await self.service.io(path.unlink, True)
                self.db.delete("workspace_spool", key)

    async def recover(self):
        for row in self.db.records("workspace_upload"):
            identity = Identity.model_validate(row["identity"])
            record = self.db.get("workspace", identity.identity_id)
            if not record:
                continue
            row["items"] = [
                self.db.get("workspace_upload_item", i["item_id"]) or i for i in row["items"]
            ]
            storage = WorkspaceStorage(Path(record["path"]), identity.identity_id)
            for item in row["items"]:
                temporary = (await self.service.io(self.service.spool, identity)) / (
                    item["item_id"] + ".part"
                )
                recovered = False
                if item["status"] == "committing" and "_sha256" in item:
                    try:
                        # A crash may occur between link(final) and unlink(staging).
                        def finish_link():
                            if temporary.exists():
                                with storage.parent(item["_path"]) as (fd, name):
                                    final = os.stat(name, dir_fd=fd, follow_symlinks=False)
                                    staged = temporary.stat()
                                    if (final.st_dev, final.st_ino) == (
                                        staged.st_dev,
                                        staged.st_ino,
                                    ):
                                        temporary.unlink()

                        await self.service.io(finish_link)
                        await self.service.io(storage.guard, row["target"], row["target_identity"])
                        await self.service.io(
                            storage.guard,
                            item["_path"].rpartition("/")[0],
                            item["_parent_identity"],
                        )
                        info = await self.service.io(storage.info, item["_path"])
                        if (
                            directory_identity(info) == item.get("_staged_identity")
                            and await self.service.io(storage.checksum, item["_path"])
                            == item["_sha256"]
                        ):
                            item.update(
                                status="succeeded",
                                entry=await self.service.io(storage.metadata, item["_path"]),
                            )
                            item.pop("error", None)
                            recovered = True
                    except (WorkspaceError, OSError):
                        pass
                if not recovered and item["status"] in {"receiving", "committing"}:
                    item.update(
                        status="failed",
                        error=WorkspaceError(
                            "UPLOAD_INTERRUPTED",
                            "service restarted; retry this file",
                            503,
                            retryable=True,
                        ).body,
                    )
                if item["status"] == "pending" and "_path" not in item:
                    item.update(
                        status="failed",
                        error=WorkspaceError(
                            "UPLOAD_INTERRUPTED",
                            "batch preparation interrupted; retry this item",
                            503,
                            retryable=True,
                        ).body,
                    )
                await self.service.io(temporary.unlink, True)
                self.db.delete("workspace_spool", item["item_id"])
                self.db.put("workspace_upload_item", item["item_id"], item)
        for row in self.db.records("workspace_archive"):
            if row["status"] in {"queued", "running"} and row["expires_at"] > time.time():
                row["status"] = "queued"
                self.db.put("workspace_archive", row["archive_id"], row)
                self.schedule(row["archive_id"])
            elif row["status"] == "failed":
                self.db.delete("workspace_spool", row["archive_id"])
            elif row["status"] == "succeeded":
                self.db.put("workspace_spool", row["archive_id"], {"reserved": row["size_bytes"]})
        await self.cleanup()

    async def cleanup(self):
        for kind, field in [("workspace_upload", "upload_id"), ("workspace_archive", "archive_id")]:
            for row in self.db.records(kind):
                if row["expires_at"] > time.time() or row[field] in self.tasks:
                    continue
                if kind == "workspace_upload" and any(
                    (row[field], i["item_id"]) in self.service.receiving for i in row["items"]
                ):
                    continue
                identity = Identity.model_validate(row["identity"])
                spool = await self.service.io(self.service.spool, identity)
                if kind == "workspace_upload":
                    for item in row["items"]:
                        await self.service.io((spool / (item["item_id"] + ".part")).unlink, True)
                        self.db.delete("workspace_spool", item["item_id"])
                        self.db.delete("workspace_upload_item", item["item_id"])
                else:
                    await self.service.io((spool / (row[field] + ".zip")).unlink, True)
                    self.db.delete("workspace_spool", row[field])
                self.db.delete(kind, row[field])

    async def start(self):
        await self.recover()

        async def sweep():
            while True:
                await asyncio.sleep(30)
                try:
                    await self.cleanup()
                except Exception:
                    logging.getLogger(__name__).exception("workspace cleanup failed")

        self.sweeper = asyncio.create_task(sweep())

    async def close(self):
        if self.sweeper:
            self.sweeper.cancel()
            await asyncio.gather(self.sweeper, return_exceptions=True)
        if self.tasks:
            await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)
