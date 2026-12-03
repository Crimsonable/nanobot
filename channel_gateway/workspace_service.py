"""Workspace business operations; journal mutations stay on the Gateway event loop."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import stat
import time
from pathlib import Path

import yaml

from agent_backend.models import digest, uid
from agent_backend.workspace_models import WorkspaceError
from agent_backend.workspace_storage import (
    WorkspaceStorage,
    directory_identity,
    filename,
    filesystem_errors,
    relative,
)
from agent_backend.workspaces import workspace_path


class WorkspaceService:
    def __init__(self, gateway):
        self.gateway = gateway
        self.settings = gateway.config.workspace
        self.io_slots = asyncio.Semaphore(self.settings.workers)
        self.locks = {}
        self.receiving = set()

    @property
    def db(self):
        return self.gateway.db

    def lock(self, identity):
        return self.locks.setdefault(identity.identity_id, asyncio.Lock())

    async def io(self, fn, *args):
        def call():
            with filesystem_errors():
                return fn(*args)

        async with self.io_slots:
            task = asyncio.create_task(asyncio.to_thread(call))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # Do not release locks / close file handles while their worker is still writing.
                await task
                raise

    def access(self, identity, write=False):
        config = self.gateway.config
        if identity.frontend_id not in config.frontends:
            raise WorkspaceError("FRONTEND_NOT_FOUND", "frontend is not registered", 404)
        runtime = config.bucket_for(identity.frontend_id)
        access = "read_write"
        if runtime.permissions_file:
            text = str(runtime.permissions_file).replace("{frontend_id}", identity.frontend_id)
            if text.startswith("/mnt/common/"):
                text = str(runtime.common_root) + text[len("/mnt/common") :]
            try:
                raw = yaml.safe_load(Path(text).read_text(encoding="utf-8")) or {}
                users = raw.get("users", [])
                keys = [(u.get("frontend_id"), u["user_id"]) for u in users]
                if len(set(keys)) != len(keys):
                    raise ValueError("duplicate users")
                for patch in [
                    raw.get("defaults", {}),
                    *(
                        u
                        for u in users
                        if u["user_id"] == identity.user_id
                        and u.get("frontend_id") in (None, identity.frontend_id)
                    ),
                ]:
                    access = patch.get("filesystem", {}).get("workspace", access)
            except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError):
                raise WorkspaceError(
                    "POLICY_UNAVAILABLE", "workspace permission configuration is invalid", 503
                ) from None
        if access not in {"read_write", "read_only", "none"}:
            raise WorkspaceError("POLICY_UNAVAILABLE", "invalid workspace access policy", 503)
        if access == "none" or (write and access != "read_write"):
            raise WorkspaceError("WORKSPACE_FORBIDDEN", "workspace operation is not permitted", 403)
        return access

    async def context(self, identity, write=False):
        await self.io(self.access, identity, write)
        row = self.db.get("workspace", identity.identity_id)
        if not row:
            raise WorkspaceError(
                "WORKSPACE_NOT_FOUND", "call ensure before using this workspace", 404
            )
        storage = WorkspaceStorage(
            Path(row["path"]), identity.identity_id, self.settings.operation_seconds
        )
        await self.io(storage.guard, "", row["root_identity"])
        return storage

    async def ensure(self, identity):
        access = await self.io(self.access, identity)
        async with self.lock(identity):
            response = await self.gateway.control.ensure_workspace(
                identity.frontend_id, identity.user_id, self.settings.api_key.get_secret_value()
            )
            expected = workspace_path(
                self.gateway.config.bucket_for(identity.frontend_id).workspace_root, identity
            )
            if (
                Path(response["path"]).absolute() != expected.absolute()
                or response["workspace_id"] != identity.identity_id
            ):
                raise WorkspaceError(
                    "WORKSPACE_MISMATCH", "control returned a different workspace", 503
                )
            storage = WorkspaceStorage(
                expected, identity.identity_id, self.settings.operation_seconds
            )
            info = await self.io(storage.info)
            self.db.put(
                "workspace",
                identity.identity_id,
                {**response, "root_identity": directory_identity(info)},
            )
            root = await self.io(storage.metadata, "")
        return {
            "workspace_id": identity.identity_id,
            **identity.model_dump(),
            "root": root,
            "access": access,
            "limits": self.settings.model_dump(exclude={"api_key", "cors_origins"}),
        }

    async def listing(self, identity, parent_id, page_size, cursor, query=None):
        storage = await self.context(identity)
        rel = storage.decode(parent_id)
        _, entries = await self.io(storage.scan, rel)
        if query is None:
            entries = [e for e in entries if e["parent_id"] == parent_id]
        else:
            entries = [e for e in entries if query.casefold() in e["name"].casefold()]
        entries.sort(
            key=lambda e: (e["type"] != "directory", e["name"].casefold(), e["relative_path"])
        )
        # Re-scan before every page: direct Agent writes are visible without filesystem watchers.
        fingerprint = digest([identity.identity_id, rel, query, entries])
        offset = 0
        if cursor:
            try:
                previous, offset, expires = json.loads(
                    base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
                )
                if (
                    previous != fingerprint
                    or time.time() > expires
                    or type(offset) is not int
                    or offset < 0
                ):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError):
                raise WorkspaceError(
                    "CURSOR_STALE",
                    "directory/search changed; reload the first page",
                    409,
                    retryable=True,
                ) from None
        selected = entries[offset : offset + page_size]
        more = offset + page_size < len(entries)
        next_cursor = (
            base64.urlsafe_b64encode(
                json.dumps([fingerprint, offset + page_size, time.time() + 300]).encode()
            )
            .decode()
            .rstrip("=")
            if more
            else ""
        )
        return {
            "items": selected,
            "total": len(entries),
            "has_more": more,
            "next_cursor": next_cursor,
            "parent_id": parent_id,
        }

    async def mkdir(self, identity, body):
        async with self.lock(identity):
            storage = await self.context(identity, True)
            parent = storage.decode(body.parent_id)
            name = filename(body.name)
            return await self.io(storage.mkdir, f"{parent}/{name}" if parent else name)

    async def rename(self, identity, entry_id, body):
        async with self.lock(identity):
            storage = await self.context(identity, True)
            return await self.io(
                storage.rename, storage.decode(entry_id), body.new_name, body.version
            )

    async def delete(self, identity, entry_id, expected):
        async with self.lock(identity):
            storage = await self.context(identity, True)
            return await self.io(storage.delete, storage.decode(entry_id), expected)

    def spool(self, identity):
        # Sibling of workspaces, same PVC/filesystem, never exposed to bucket workspace mounts.
        root = (
            self.gateway.config.bucket_for(identity.frontend_id).workspace_root.parent
            / ".workspace-transfer"
        )
        path = root / identity.identity_id
        for part in [path, *path.parents]:
            if part.is_symlink():
                raise WorkspaceError("STORAGE_ERROR", "invalid temporary storage path", 503)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path

    def task(self, kind, identity, task_id):
        row = self.db.get(kind, task_id)
        if not row or row["identity"] != identity.model_dump():
            raise WorkspaceError("TASK_NOT_FOUND", "task not found in this workspace", 404)
        if row["expires_at"] <= time.time():
            raise WorkspaceError("TASK_EXPIRED", "task has expired; create a new task", 410)
        if kind == "workspace_upload":
            row["items"] = [
                self.db.get("workspace_upload_item", i["item_id"]) or i for i in row["items"]
            ]
        return row

    @staticmethod
    def upload_view(row):
        items = [{k: v for k, v in item.items() if not k.startswith("_")} for item in row["items"]]
        files = [item for item in items if item["type"] == "file"]
        counts = {
            status: sum(i["status"] == status for i in items)
            for status in ("succeeded", "failed", "pending", "receiving", "committing")
        }
        state = (
            "uploading"
            if counts["receiving"] or counts["committing"]
            else "pending"
            if counts["pending"]
            else "partial_success"
            if counts["failed"] and counts["succeeded"]
            else "failed"
            if counts["failed"]
            else "succeeded"
        )
        return {
            "upload_id": row["upload_id"],
            **row["identity"],
            "status": state,
            "items": items,
            "total_items": len(items),
            "total_files": len(files),
            "completed_items": counts["succeeded"],
            "failed_items": counts["failed"],
            "completed_files": sum(i["status"] == "succeeded" for i in files),
            "total_bytes": sum(i["size_bytes"] for i in files),
            "received_bytes": sum(i.get("received_bytes", 0) for i in files),
            "expires_at": row["expires_at"],
        }

    async def create_upload(self, identity, body):
        async with self.lock(identity):
            storage = await self.context(identity, True)
            key = "up_" + digest([identity.identity_id, body.client_batch_id])
            fingerprint = digest(body.model_dump())
            existing = self.db.get("workspace_upload", key)
            if existing:
                existing = self.task("workspace_upload", identity, key)
                if existing["fingerprint"] != fingerprint:
                    raise WorkspaceError(
                        "BATCH_CONFLICT", "batch ID was used with a different manifest", 409
                    )
                return self.upload_view(existing)
            entries = body.entries
            files = [e for e in entries if e.type == "file"]
            if (
                len(entries) > self.settings.batch_entries
                or len(files) > self.settings.batch_files
                or sum(e.size_bytes for e in files) > self.settings.batch_bytes
                or any(e.size_bytes > self.settings.file_bytes for e in files)
            ):
                raise WorkspaceError(
                    "UPLOAD_LIMIT", "upload manifest exceeds configured limits", 413
                )
            paths, clients = set(), set()
            for entry in entries:
                relative(entry.relative_path)
                if entry.relative_path in paths or entry.client_item_id in clients:
                    raise WorkspaceError(
                        "DUPLICATE_ITEM", "manifest paths and client item IDs must be unique"
                    )
                if entry.type == "directory" and (entry.size_bytes or entry.sha256):
                    raise WorkspaceError(
                        "INVALID_DIRECTORY", "directory entries must have size 0 and no checksum"
                    )
                paths.add(entry.relative_path)
                clients.add(entry.client_item_id)
            directories = {e.relative_path for e in entries if e.type == "directory"}
            for entry in entries:
                parent = entry.relative_path.rpartition("/")[0]
                if parent and parent not in directories:
                    raise WorkspaceError(
                        "MISSING_DIRECTORY",
                        "manifest must explicitly include every parent directory",
                    )
            target = storage.decode(body.target_directory_id)
            info = await self.io(storage.info, target)
            if not stat.S_ISDIR(info.st_mode):
                raise WorkspaceError("NOT_A_DIRECTORY", "upload target must be a directory")
            row = {
                "upload_id": key,
                "identity": identity.model_dump(),
                "fingerprint": fingerprint,
                "target": target,
                "target_identity": directory_identity(info),
                "expires_at": time.time() + self.settings.task_ttl_seconds,
                "items": [
                    {
                        **e.model_dump(),
                        "item_id": uid("item_"),
                        "status": "pending",
                        "received_bytes": 0,
                    }
                    for e in entries
                ],
            }
            # Persist intent before creating directories, so retries keep the same batch.
            self.db.put("workspace_upload", key, row)
            for item in sorted(
                row["items"],
                key=lambda e: (e["relative_path"].count("/"), e["type"] != "directory"),
            ):
                path = f"{target}/{item['relative_path']}" if target else item["relative_path"]
                parent = path.rpartition("/")[0]
                item["_path"] = path
                try:
                    await self.io(storage.guard, target, row["target_identity"])
                    ancestor = item["relative_path"].rpartition("/")[0]
                    if ancestor:
                        owner = next(i for i in row["items"] if i["relative_path"] == ancestor)
                        if owner["status"] != "succeeded":
                            raise WorkspaceError(
                                "PARENT_FAILED", "parent directory could not be created", 409
                            )
                    item["_parent_identity"] = directory_identity(
                        await self.io(storage.info, parent)
                    )
                    if item["type"] == "directory":
                        item["entry"] = await self.io(storage.mkdir, path)
                        item["_directory_identity"] = directory_identity(
                            await self.io(storage.info, path)
                        )
                        item["status"] = "succeeded"
                    else:
                        try:
                            await self.io(storage.info, path)
                        except WorkspaceError as exc:
                            if exc.status != 404:
                                raise
                        else:
                            raise WorkspaceError("NAME_CONFLICT", "destination already exists", 409)
                except WorkspaceError as exc:
                    item.update(status="failed", error=exc.body)
                self.db.put("workspace_upload_item", item["item_id"], item)
            return self.upload_view(row)

    def update_item(self, upload_id, item_id, **updates):
        item = self.db.get("workspace_upload_item", item_id)
        if item is None:
            row = self.db.get("workspace_upload", upload_id)
            item = next(i for i in row["items"] if i["item_id"] == item_id)
        item.update(updates)
        if updates.get("status") in {"pending", "receiving", "succeeded"}:
            item.pop("error", None)
        self.db.put("workspace_upload_item", item_id, item)
        return item

    async def retry_item(self, identity, upload_id, item_id):
        async with self.lock(identity):
            storage = await self.context(identity, True)
            row = self.task("workspace_upload", identity, upload_id)
            item = next((i for i in row["items"] if i["item_id"] == item_id), None)
            if item is None:
                raise WorkspaceError("ITEM_NOT_FOUND", "upload item not found", 404)
            if (upload_id, item_id) in self.receiving:
                raise WorkspaceError("ITEM_BUSY", "item is being uploaded", 409)
            if item["status"] == "succeeded":
                return self.upload_view(row)
            await self.io(storage.guard, row["target"], row["target_identity"])
            ancestor = item["relative_path"].rpartition("/")[0]
            if ancestor:
                parent_item = next(i for i in row["items"] if i["relative_path"] == ancestor)
                if parent_item["status"] != "succeeded":
                    raise WorkspaceError("PARENT_FAILED", "retry the parent directory first", 409)
            path = (
                f"{row['target']}/{item['relative_path']}"
                if row["target"]
                else item["relative_path"]
            )
            parent = path.rpartition("/")[0]
            info = await self.io(storage.info, parent)
            expected = item.get("_parent_identity", directory_identity(info))
            if ancestor and "_directory_identity" in parent_item:
                expected = parent_item["_directory_identity"]
            await self.io(storage.guard, parent, expected)
            updates = {
                "_path": path,
                "_parent_identity": expected,
                "status": "pending",
                "received_bytes": 0,
            }
            if item["type"] == "directory":
                updates.update(entry=await self.io(storage.mkdir, path), status="succeeded")
                updates["_directory_identity"] = directory_identity(
                    await self.io(storage.info, path)
                )
            self.update_item(upload_id, item_id, **updates)
            return self.upload_view(self.task("workspace_upload", identity, upload_id))

    def reserve_spool(self, size, owner):
        used = sum(r["reserved"] for r in self.db.records("workspace_spool"))
        if used + size > self.settings.spool_bytes:
            raise WorkspaceError(
                "SPOOL_FULL", "temporary storage quota exceeded", 503, retryable=True
            )
        self.db.put("workspace_spool", owner, {"reserved": size})

    async def upload(self, identity, upload_id, item_id, request):
        storage = await self.context(identity, True)
        row = self.task("workspace_upload", identity, upload_id)
        item = next((i for i in row["items"] if i["item_id"] == item_id), None)
        if not item or item["type"] != "file":
            raise WorkspaceError("ITEM_NOT_FOUND", "file upload item not found", 404)
        lock_key = (upload_id, item_id)
        if lock_key in self.receiving:
            raise WorkspaceError(
                "ITEM_BUSY", "this file is already being uploaded", 409, retryable=True
            )
        self.receiving.add(lock_key)
        temporary, stream, reserved = None, None, False
        previously_succeeded = item["status"] == "succeeded"
        try:
            await self.io(storage.guard, row["target"], row["target_identity"])
            if "_parent_identity" not in item:
                raise WorkspaceError(
                    "PARENT_FAILED", "create a new batch after fixing the parent directory", 409
                )
            await self.io(storage.guard, item["_path"].rpartition("/")[0], item["_parent_identity"])
            if not previously_succeeded:
                self.reserve_spool(item["size_bytes"], item_id)
                reserved = True
                temporary = await self.io(self.spool, identity)
                temporary = temporary / (item_id + ".part")
                stream = await self.io(lambda: temporary.open("xb"))
                self.update_item(upload_id, item_id, status="receiving", received_bytes=0)
            checksum, count, deadline = (
                hashlib.sha256(),
                0,
                time.monotonic() + self.settings.operation_seconds,
            )
            async with asyncio.timeout(self.settings.operation_seconds):
                async for chunk in request.stream():
                    count += len(chunk)
                    if count > item["size_bytes"] or count > self.settings.file_bytes:
                        raise WorkspaceError(
                            "FILE_TOO_LARGE",
                            "received bytes exceed declared size or file limit",
                            413,
                        )
                    checksum.update(chunk)
                    if stream:
                        await self.io(stream.write, chunk)
                        self.update_item(upload_id, item_id, received_bytes=count)
                    if time.monotonic() > deadline:
                        raise TimeoutError()
            actual_hash = checksum.hexdigest()
            if count != item["size_bytes"] or (item["sha256"] and item["sha256"] != actual_hash):
                raise WorkspaceError(
                    "CONTENT_MISMATCH", "received size or SHA-256 does not match manifest", 409
                )
            if previously_succeeded:
                if (
                    actual_hash != item["_sha256"]
                    or await self.io(storage.checksum, item["_path"]) != actual_hash
                ):
                    raise WorkspaceError(
                        "CONTENT_MISMATCH", "successful upload item has different content", 409
                    )
                return self.upload_view(self.task("workspace_upload", identity, upload_id))
            await self.io(stream.flush)
            await self.io(os.fsync, stream.fileno())
            await self.io(stream.close)
            stream = None
            staged_identity = directory_identity(await self.io(temporary.stat))
            self.update_item(
                upload_id,
                item_id,
                status="committing",
                _sha256=actual_hash,
                _staged_identity=staged_identity,
            )
            async with self.lock(identity):
                await self.io(self.access, identity, True)
                await self.io(storage.guard, row["target"], row["target_identity"])
                entry = await self.io(
                    storage.commit, temporary, item["_path"], item["_parent_identity"]
                )
                self.update_item(upload_id, item_id, status="succeeded", entry=entry)
            return self.upload_view(self.task("workspace_upload", identity, upload_id))
        except BaseException as exc:
            if isinstance(exc, WorkspaceError):
                error = exc
            else:
                error = WorkspaceError(
                    "UPLOAD_INTERRUPTED",
                    "upload was interrupted; retry this item",
                    503,
                    retryable=True,
                )
            if not previously_succeeded:
                current = self.db.get("workspace_upload_item", item_id)
                recovered = False
                if current and current["status"] == "committing":
                    try:
                        # A disconnected caller may cancel after the atomic commit finished.
                        info = await self.io(storage.info, item["_path"])
                        if (
                            directory_identity(info) == current.get("_staged_identity")
                            and await self.io(storage.checksum, item["_path"]) == current["_sha256"]
                        ):
                            self.update_item(
                                upload_id,
                                item_id,
                                status="succeeded",
                                entry=await self.io(storage.metadata, item["_path"]),
                            )
                            recovered = True
                    except WorkspaceError:
                        pass
                if not recovered:
                    self.update_item(upload_id, item_id, status="failed", error=error.body)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise error from exc
        finally:
            if stream:
                await self.io(stream.close)
            if temporary:
                await self.io(temporary.unlink, True)
            if reserved:
                self.db.delete("workspace_spool", item_id)
            self.receiving.discard(lock_key)
