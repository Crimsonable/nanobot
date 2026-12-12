"""Route sessions to a shared pool or a deterministic user-owned bucket."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from uuid import uuid4

import httpx

from agent_backend.adapter_client import AdapterClient
from agent_backend.config import (
    BUCKET_SUFFIX_LENGTH,
    ControlConfig,
    bucket_name_prefix,
    individual_bucket_id,
)
from agent_backend.file_io import file_io
from agent_backend.logging_config import request_stage
from agent_backend.models import Identity, session_key
from agent_backend.session_history import SessionBusyError
from agent_backend.workspaces import workspace_path
from container_up.bucket_manager import BucketManager, BucketMissingError
from container_up.journal import ControlJournal
from container_up.workspace_registry import ensure_workspace, prepare_directory

log = logging.getLogger(__name__)


class BucketScheduler:
    def __init__(self, config: ControlConfig, db: ControlJournal, interrupt_requests: Callable[[str], None], collect_results=None):
        self.config = config
        self.db = db
        self.clients: dict[str, tuple[dict, AdapterClient]] = {}
        self.interrupt_requests = interrupt_requests
        self.collect_results = collect_results
        self.manager = BucketManager(config, db)
        self.start_locks: dict[str, asyncio.Lock] = {}
        self.pins: dict[str, int] = {}
        self.reservations: dict[str, int] = {}
        self.stopped: dict[str, asyncio.Event] = {}
        # An unregistered reservation can survive a crash. Only startup needs a full sweep.
        with self.db.transaction():
            for binding in self.db.records("binding"):
                self.release(binding["session_key"])

    def check_owner(self, bucket: dict, identity: Identity) -> None:
        if bucket["frontend_id"] != identity.frontend_id:
            raise PermissionError("session bucket frontend mismatch")
        if bucket["behavior"] == "individual" and (
                bucket["owner"] != identity.model_dump()
                or bucket["bucket_id"] != individual_bucket_id(identity)):
            raise PermissionError("individual bucket owner mismatch")

    def matches_mode(self, bucket: dict, identity: Identity) -> bool:
        self.check_owner(bucket, identity)
        return bucket["behavior"] == self.config.bucket_for(identity.frontend_id).behavior

    @staticmethod
    def matches_endpoint(bucket: dict, endpoint: dict | None) -> bool:
        return endpoint is not None and bucket["status"] == "running" and bucket.get("adapter") == endpoint

    def connected_buckets(self) -> list[str]:
        return [bucket["bucket_id"] for bucket in self.db.records("bucket")
                if bucket.get("adapter") and bucket["status"] == "running"]

    async def client(self, bucket_id: str) -> AdapterClient:
        endpoint = self.db.get("bucket", bucket_id).get("adapter")
        if not endpoint:
            await self.ready(bucket_id, recover=True)
            endpoint = self.db.get("bucket", bucket_id)["adapter"]
        current = self.clients.get(bucket_id)
        if not current or current[0] != endpoint:
            if current:
                await current[1].close()
            current = (endpoint, AdapterClient(endpoint))
            self.clients[bucket_id] = current
        return current[1]

    async def close(self):
        try:
            for _, client in self.clients.values():
                await client.close()
        finally:
            await self.manager.close()

    def active_bucket(self, bucket_id: str) -> dict | None:
        bucket = self.db.get("bucket", bucket_id)
        return bucket if bucket and bucket["status"] in {"creating", "running", "draining"} else None

    async def output_bucket(self, bucket_id: str) -> dict | None:
        bucket = self.db.get("bucket", bucket_id)
        if not bucket or bucket["status"] == "missing":
            return None
        if bucket["status"] in {"idle", "draining"}:
            # Follow the request's original bucket through any in-progress retirement.
            with self.hold(bucket_id):
                await self.ready(bucket_id)
            bucket = self.db.get("bucket", bucket_id)
        if "native_idle_since" in bucket:
            self.touch(bucket_id)
        return bucket

    def bindings(self, bucket_id: str) -> list[dict]:
        return [b for b in self.db.records("binding") if b.get("bucket_id") == bucket_id]

    def busy(self, bucket_id: str, *, awaiting_admission_only=False) -> bool:
        return bool(self.pins.get(bucket_id) or any(
            bucket_id in (m["source"], m["target"]) for m in self.db.records("migration"))
            or self.db.bucket_has_pending(bucket_id, awaiting_admission_only=awaiting_admission_only))

    def protected(self, bucket_id: str) -> bool:
        """Protect placement, migration and the handoff; native execution owns all later work."""
        return self.busy(bucket_id, awaiting_admission_only=True)

    @contextmanager
    def hold(self, bucket_id: str):
        """Prevent a drain until the caller releases the bucket."""
        self.pins[bucket_id] = self.pins.get(bucket_id, 0) + 1
        try:
            yield
        finally:
            self.pins[bucket_id] -= 1

    def touch(self, bucket_id: str, *, reset_idle=True):
        bucket = self.db.get("bucket", bucket_id)
        if bucket:
            if reset_idle:
                bucket.pop("native_idle_since", None)
            self.db.put("bucket", bucket_id, {**bucket, "last_active_at": time.time()})

    def _update_bucket(self, bucket_id: str, **changes) -> None:
        # Read after the network call so a concurrent touch is preserved.
        current = self.db.get("bucket", bucket_id)
        if any(current.get(key) != value for key, value in changes.items()):
            self.db.put("bucket", bucket_id, {**current, **changes})

    def release(self, key: str) -> None:
        """Keep a slot through placement, migration and the last pending request."""
        if self.reservations.get(key) or self.db.get("migration", key):
            return
        binding = self.db.get("binding", key)
        if binding and not self.db.session_has_pending(binding):
            self.db.delete("binding", key)
            self.touch(binding["bucket_id"], reset_idle=False)

    def _pool_target(self, frontend_id: str, key: str) -> str | None:
        load = self.db.binding_counts()
        capacity = self.config.bucket_pool.max_sessions_per_bucket
        # A dormant original bucket can wake in place, preserving session history.
        if catalog := self.db.get("session", key):
            previous = self.db.get("bucket", catalog["bucket_id"])
            if (previous and previous["frontend_id"] == frontend_id and previous["behavior"] == "pool"
                    and previous["status"] in {"creating", "running", "idle", "draining"}
                    and load.get(previous["bucket_id"], 0) < capacity):
                return previous["bucket_id"]

        candidates = (
            b for b in self.db.records("bucket")
            if b["frontend_id"] == frontend_id and b["behavior"] == "pool"
            and (b["status"] == "creating" or (b["status"] == "running" and b.get("adapter")))
            and load.get(b["bucket_id"], 0) < capacity
        )
        ttl = self.config.frontend_idle_ttl_seconds.get(frontend_id, 0)
        now = time.time()

        def priority(bucket):
            occupied = load.get(bucket["bucket_id"], 0)
            waiting = ttl > 0 and occupied == 0
            remaining = max(0, bucket.get("native_idle_since", bucket["last_active_at"]) + ttl - now) if waiting else 0
            return waiting, -remaining, bucket["status"] != "running", occupied

        bucket = min(candidates, default=None, key=priority)
        return bucket["bucket_id"] if bucket else None

    def reserve(self, identity: Identity, chat_id: str, preferred_bucket: str | None = None) -> dict:
        """Commit the binding and capacity reservation together on the CU loop."""
        key = session_key(identity, chat_id)
        with self.db.transaction():
            movement = self.db.get("migration", key)
            existing = self.db.get("binding", key)
            if existing:
                bucket = self.db.get("bucket", existing["bucket_id"])
                if not bucket or bucket["frontend_id"] != identity.frontend_id:
                    raise ValueError("bucket frontend ownership mismatch")
                if not self.matches_mode(bucket, identity) and not movement:
                    raise SessionBusyError(bucket["bucket_id"])
                self.touch(bucket["bucket_id"])
                return existing
            runtime = self.config.bucket_for(identity.frontend_id)
            workspace = str(workspace_path(runtime.workspace_root, identity))
            preferred_bucket = movement["target"] if movement else preferred_bucket
            if runtime.behavior == "individual" and not movement:
                preferred_bucket = individual_bucket_id(identity)
                if not self.db.get("bucket", preferred_bucket):
                    self.db.put("bucket", preferred_bucket, self.new_bucket(preferred_bucket, identity, runtime.behavior))
            if not preferred_bucket:
                preferred_bucket = self._pool_target(identity.frontend_id, key)
            if preferred_bucket:
                bucket = self.db.get("bucket", preferred_bucket)
                if not bucket:
                    raise PermissionError("session bucket frontend mismatch")
                self.check_owner(bucket, identity)
                if not movement and bucket["behavior"] != runtime.behavior:
                    raise PermissionError("bucket does not match frontend routing mode")
            else:
                prefix = bucket_name_prefix(self.config.bucket_pool.name_prefix, identity.frontend_id)
                bucket_id = f"{prefix}-{uuid4().hex[:BUCKET_SUFFIX_LENGTH]}"
                bucket = self.new_bucket(bucket_id, identity, runtime.behavior)
            bucket_id = bucket["bucket_id"]
            self.db.put("bucket", bucket_id, {**bucket, "frontend_id": identity.frontend_id,
                                              "last_active_at": time.time()})
            binding = {"bucket_id": bucket_id, "identity_id": identity.identity_id, "identity": identity.model_dump(),
                       "session_key": key, "chat_id": chat_id, "workspace_path": workspace}
            self.db.put("binding", key, binding)
            return binding

    @staticmethod
    def new_bucket(bucket_id, identity, behavior):
        return {"bucket_id": bucket_id, "frontend_id": identity.frontend_id,
                "behavior": behavior,
                "owner": identity.model_dump() if behavior == "individual" else None,
                "created_at": time.time(), "last_active_at": time.time(), "status": "creating",
                "password": secrets.token_urlsafe(32)}

    async def ready(self, bucket_id: str, *, recover: bool = False):
        async with self.start_locks.setdefault(bucket_id, asyncio.Lock()), asyncio.timeout(self.config.bucket_pool.ready_timeout_seconds):
            bucket = self.db.get("bucket", bucket_id)
            if bucket["status"] == "draining":
                await self.stopped.setdefault(bucket_id, asyncio.Event()).wait()
                bucket = self.db.get("bucket", bucket_id)
            if bucket["status"] == "missing" or (bucket["status"] != "creating" and
                    not await self.manager.exists(bucket_id, bucket["frontend_id"])):
                await self.missing(bucket_id)
                if not recover:
                    raise BucketMissingError(bucket_id)
                bucket = {**self.db.get("bucket", bucket_id), "status": "creating"}
                self.db.put("bucket", bucket_id, bucket)
            needs_start = bucket["status"] != "running" or not bucket.get("adapter")
            if needs_start:
                self.touch(bucket_id)
                await self.manager.ensure(bucket_id, bucket["frontend_id"], bucket["password"],
                                          allow_create=bucket["status"] == "creating")
            while True:
                endpoint = await self.manager.endpoint(bucket_id, bucket["frontend_id"], bucket["password"])
                if endpoint:
                    self._update_bucket(bucket_id, adapter=endpoint)
                    try:
                        if (await (await self.client(bucket_id)).ready()
                                and self.db.get("bucket", bucket_id).get("adapter") == endpoint):
                            break
                    except httpx.HTTPError:
                        pass
                await asyncio.sleep(0.5)
            self._update_bucket(bucket_id, status="running")
            return "cold" if needs_start else "warm"

    async def missing(self, bucket_id: str):
        bucket = self.db.get("bucket", bucket_id)
        self.db.put("bucket", bucket_id, {**bucket, "status": "missing", "adapter": None})
        await self.manager.wait_stopped(bucket_id)
        self.interrupt_requests(bucket_id)
        self.stopped.setdefault(bucket_id, asyncio.Event()).set()

    @asynccontextmanager
    async def assignment(self, identity: Identity, chat_id: str, preferred_bucket: str | None = None,
                         *, request_id: str | None = None):
        key = session_key(identity, chat_id)
        # Slow mounts must not hold a capacity slot, a journal transaction or a bucket pin.
        workspace = await ensure_workspace(self.config, self.db, identity)
        while True:
            binding = self.reserve(identity, chat_id, preferred_bucket)
            bucket_id = binding["bucket_id"]
            self.reservations[key] = self.reservations.get(key, 0) + 1
            with self.hold(bucket_id):
                try:
                    try:
                        recover = (self.db.get("bucket", bucket_id)["behavior"] == "individual"
                                   or any(m["target"] == bucket_id for m in self.db.records("migration")))
                        bucket_start = await self.ready(bucket_id, recover=recover)
                    except BucketMissingError:
                        if any(m["target"] == bucket_id for m in self.db.records("migration")):
                            raise RuntimeError("migration target could not be restarted") from None
                        continue  # Retry startup. A loss after yield is handled by the submitter.
                    if request_id:
                        request_stage(request_id, "bucket_ready", bucket_id=bucket_id, bucket_start=bucket_start)
                    # Both directory checks and Pod probes can yield to reconciliation.
                    endpoint = self.db.get("bucket", bucket_id)["adapter"]
                    await file_io(prepare_directory, Path(workspace["path"]))
                    if not self.matches_endpoint(self.db.get("bucket", bucket_id), endpoint):
                        continue
                    yield binding, endpoint
                    return
                finally:
                    self.reservations[key] -= 1
                    if not self.reservations[key]:
                        del self.reservations[key]
                    with self.db.transaction():
                        self.release(key)

    async def sweep(self):
        for entry in self.db.records("bucket"):
            bucket_id = entry["bucket_id"]
            # Re-read after any await for the previous bucket. Check and mark
            # draining before yielding, so placement sees the new status.
            bucket = self.db.get("bucket", bucket_id)
            if bucket["status"] == "missing":
                await self.missing(bucket_id)
                continue
            if bucket["status"] == "idle":
                continue
            ttl = self.config.frontend_idle_ttl_seconds.get(bucket["frontend_id"], 0)
            if bucket["status"] != "draining" and (ttl == 0 or bucket["status"] != "running"):
                continue
            if bucket["status"] != "draining" and self.protected(bucket_id):
                self.touch(bucket_id)
                continue
            replicas = await self.manager.desired_replicas(bucket_id, bucket["frontend_id"])
            if replicas is None:
                await self.missing(bucket_id)
                continue
            if replicas:
                # Discover the current Pod directly. ready() waits for this drain to finish.
                endpoint = await self.manager.endpoint(bucket_id, bucket["frontend_id"], bucket["password"])
                if not endpoint:
                    continue
                self._update_bucket(bucket_id, adapter=endpoint)
                client = await self.client(bucket_id)
                busy = (await client.status())["busy"]
                bucket = self.db.get("bucket", bucket_id)
                if busy or self.protected(bucket_id):
                    self.touch(bucket_id)
                    if bucket["status"] == "draining":
                        self._update_bucket(bucket_id, status="running")
                        self.stopped.setdefault(bucket_id, asyncio.Event()).set()
                    continue
                if bucket["status"] != "draining":
                    now = time.time()
                    if "native_idle_since" not in bucket:
                        self.db.put("bucket", bucket_id, {**bucket, "native_idle_since": now})
                        continue
                    if now - bucket["native_idle_since"] < ttl:
                        continue
                    # Gate new placement before the final native state check.
                    self.stopped.setdefault(bucket_id, asyncio.Event()).clear()
                    self.db.put("bucket", bucket_id, {**bucket, "status": "draining"})
                    if (await client.status())["busy"] or self.protected(bucket_id):
                        self.touch(bucket_id)
                        self._update_bucket(bucket_id, status="running")
                        self.stopped[bucket_id].set()
                        continue
                if self.collect_results:
                    await self.collect_results(bucket_id)
                await self.manager.scale(bucket_id, 0)
            else:
                await self.manager.wait_stopped(bucket_id)
            self._update_bucket(bucket_id, status="idle")
            log.info("bucket retired after native idle bucket_id=%s", bucket_id)
            self.stopped.setdefault(bucket_id, asyncio.Event()).set()

    async def run(self):
        while True:
            try:
                # Finish an interrupted shutdown before waking the same bucket.
                await self.sweep()
                # Recover accepted work after a CU restart or missing workload. Do not reassign it.
                for bucket in self.db.records("bucket"):
                    if bucket["status"] in {"creating", "running"} and self.busy(bucket["bucket_id"]):
                        await self.ready(bucket["bucket_id"])
            except Exception:
                log.exception("bucket pool reconciliation failed; will retry")
            await asyncio.sleep(self.config.bucket_pool.sweep_interval_seconds)
