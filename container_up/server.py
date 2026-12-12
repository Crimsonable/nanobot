from __future__ import annotations

import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from weakref import WeakValueDictionary

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from agent_backend.cancellation import is_cancel_command, pending_cancellation, record_cancellation
from agent_backend.config import ControlConfig
from agent_backend.http_errors import install_http_errors
from agent_backend.ingress import Inbound
from agent_backend.models import (
    ExecutionStatus,
    Identity,
    Submit,
    digest,
    request_session_key,
    session_key,
    uid,
)
from agent_backend.protocol import PROTOCOL_VERSION, CancelRequest
from agent_backend.request_model import RequestModelStore
from agent_backend.session_history import SessionBusyError
from agent_backend.workspace_access import relative_project_path
from agent_backend.workspace_models import WorkspaceError
from agent_backend.workspaces import workspace_path
from container_up.bucket_manager import BucketMissingError
from container_up.bucket_scheduler import BucketScheduler
from container_up.journal import ControlJournal
from container_up.session_manager import SessionManager
from container_up.workspace_registry import ensure_workspace as register_workspace

log = logging.getLogger(__name__)


class ControlService:
    def __init__(self, config: ControlConfig):
        self.config = config
        self.db = ControlJournal(config.state_root / "control.sqlite")
        if any(r.get("protocol_version") != PROTOCOL_VERSION for r in self.db.pending_requests()):
            self.db.close()
            raise RuntimeError("in-flight requests use an older protocol; drain with the old release before upgrading")
        self.request_models = RequestModelStore(config.state_root)
        self.session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.pool = BucketScheduler(config, self.db, self.interrupt_bucket_requests, self.collect_bucket_results)
        self.sessions = SessionManager(config, self.db, self.pool)
        self.pending: set[asyncio.Task] = set()
        self.retries: set[str] = set()
        self.retry_ready = asyncio.Event()
        self.admission_waiters: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()

    def _shield(self, work):
        """Finish accepted submissions even if the HTTP caller disconnects."""
        task = asyncio.create_task(work)
        self.pending.add(task)

        def finished(done):
            self.pending.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        return asyncio.shield(task)


    def interrupt_bucket_requests(self, bucket_id: str) -> None:
        with self.db.transaction():
            for key in self.sessions.interrupt_requests(bucket_id):
                self.pool.release(key)
        for rid in list(self.admission_waiters):
            if self.db.get("request", rid)["bucket_id"] == bucket_id:
                self.signal_admission(rid)

    def require_frontend(self, frontend_id: str) -> None:
        if frontend_id not in self.config.frontends:
            raise HTTPException(404, "frontend is not registered")

    def request(self, frontend_id, request_id):
        self.require_frontend(frontend_id)
        row = self.db.get("request", request_id)
        if not row or row["submit"]["identity"]["frontend_id"] != frontend_id:
            raise HTTPException(404, "request not found")
        return row

    async def wait_admission(self, frontend_id, request_id):
        row = self.request(frontend_id, request_id)
        if not row.get("admitted") and not row.get("result"):
            changed = self.admission_waiters.setdefault(request_id, asyncio.Event())
            await changed.wait()
            row = self.request(frontend_id, request_id)
        return row

    def signal_admission(self, rid):
        if changed := self.admission_waiters.pop(rid, None):
            changed.set()

    async def submit(self, frontend_id: str, inbound: Inbound) -> dict:
        return await self._shield(self._place(frontend_id, inbound))

    def _existing_request(self, request_id: str, fingerprint: str) -> dict | None:
        row = self.db.get("request", request_id)
        if row and row["hash"] != fingerprint:
            raise HTTPException(409, "request_id already used for different input")
        return row

    async def _place(self, frontend_id: str, inbound: Inbound) -> dict:
        self.require_frontend(frontend_id)
        identity = Identity(frontend_id=frontend_id, user_id=inbound.user_id)
        request_id = inbound.request_id or uid("req_")
        inputs = inbound.wire(exclude={"request_id"})
        project_path = inbound.project_path
        if project_path is not None:
            root = workspace_path(self.config.bucket_for(frontend_id).workspace_root, identity)
            project_path = relative_project_path(root, project_path)
            inputs["project_path"] = project_path
        fingerprint = digest({"identity": identity.model_dump(), "input": inputs})
        key = session_key(identity, inbound.chat_id)
        async with self.session_locks.setdefault(key, asyncio.Lock()):
            if existing := self._existing_request(request_id, fingerprint):
                await self._advance_request(existing)
                return self.db.get("request", request_id)
            submit = Submit(request_id=request_id, chat_id=inbound.chat_id, identity=identity,
                            content=inbound.content, attachments=inbound.attachment_references(),
                            metadata=inbound.metadata, notify_control=True)
            preferred_bucket = None
            while True:
                try:
                    async with self.pool.assignment(identity, inbound.chat_id, preferred_bucket, request_id=request_id) as binding:
                        # Another identity may have claimed the ID during bucket startup.
                        if existing := self._existing_request(request_id, fingerprint):
                            return existing
                        bucket_id = binding["bucket_id"]
                        endpoint = self.db.get("bucket", bucket_id)["adapter"]
                        workspace = Path(binding["workspace_path"])
                        submit.session_id = await self.sessions.prepare(submit, bucket_id, workspace, project_path)
                        bucket = self.db.get("bucket", bucket_id)
                        if not self.pool.matches_mode(bucket, identity):
                            # Finish a recorded transfer before selecting the current mode's target.
                            preferred_bucket = None
                            continue
                        if inbound.model_override and not submit.model_config_ref:
                            submit.model_config_ref = await self.request_models.save_async(request_id, inbound.model_override)
                            bucket = self.db.get("bucket", bucket_id)
                        # assignment() pins the checked Pod through admission. Re-prepare if
                        # reconciliation changed its generation during the session RPCs.
                        if bucket["status"] != "running" or bucket.get("adapter") != endpoint:
                            continue
                        row = self.register(submit, binding, fingerprint, inbound.gateway_context)
                        try:
                            await self._advance_request(row)
                        except httpx.HTTPError:
                            self.schedule_retry(request_id)
                            log.warning("adapter admission pending request_id=%s", request_id)
                        except Exception:
                            if not self.db.get("request", request_id).get("result"):
                                self.schedule_retry(request_id)
                            raise
                        return self.db.get("request", request_id)
                except BucketMissingError:
                    continue
                except SessionBusyError as exc:
                    source = self.db.get("bucket", exc.bucket_id)
                    if not self.pool.matches_mode(source, identity):
                        raise HTTPException(503, "session is draining before bucket migration",
                                            headers={"Retry-After": "1"}) from exc
                    active = self.db.get("binding", key)
                    if active and active["bucket_id"] != exc.bucket_id:
                        raise HTTPException(409, "session has pending work in another bucket") from exc
                    preferred_bucket = exc.bucket_id

    def register(self, submit: Submit, binding: dict, fingerprint: str, gateway_context=None) -> dict:
        request_id = submit.request_id
        record = {"request_id": request_id, "hash": fingerprint, "bucket_id": binding["bucket_id"],
                  "protocol_version": PROTOCOL_VERSION,
                  "chat_id": submit.chat_id,
                  "submit": submit.model_dump(mode="json"), "status": "queued"}
        if gateway_context is not None:
            record["gateway_context"] = gateway_context.model_dump()
        with self.db.transaction():
            if self.db.get("request", request_id):
                raise HTTPException(409, "concurrent duplicate request; query the existing request")
            if self.db.get("binding", submit.session_key) != binding:
                raise RuntimeError("bucket binding changed during request submission")
            self.db.put("request", request_id, record)
        log.info("request queued bucket_id=%s request_id=%s identity_id=%s", record["bucket_id"], request_id, submit.identity.identity_id)
        return record

    async def _advance_request(self, row, *, recover=False):
        if row.get("result"):
            return
        if row.get("admitted"):
            if not recover:
                return
            # A committed Adapter result wins over a later deadline or cancellation.
            await self.observe(row)
            row = self.db.get("request", row["request_id"])
            if row.get("result"):
                return
        cancel = pending_cancellation(row)
        if cancel is not None:
            await self._cancel(row, cancel)
        elif not row.get("admitted"):
            await self._admit(row)

    async def _admit(self, row):
        submit = Submit.model_validate(row["submit"])
        if is_cancel_command(submit.content):
            for rid in self.db.pending_request_ids(row["submit"]):
                if rid != row["request_id"]:
                    await self.cancel(rid)
            self.complete(ExecutionStatus(request_id=row["request_id"], status="completed"))
            return
        model = None
        if submit.model_config_ref:
            model = (await asyncio.to_thread(self.request_models.load, submit.model_config_ref)).wire()
            if self.db.get("request", submit.request_id).get("result"):
                return
        client = await self.pool.client(row["bucket_id"])
        try:
            await client.submit(submit.model_dump(mode="json"), model)
        except WorkspaceError as exc:
            # The directory can disappear between preparing the session and admitting its first input.
            if exc.status < 500:
                self.complete(ExecutionStatus(request_id=submit.request_id, status="failed", error=str(exc)))
            raise
        self.db.mark_admitted(submit.request_id)
        self.signal_admission(submit.request_id)

    def complete(self, result: ExecutionStatus, *, admitted=False):
        with self.db.transaction():
            row = self.db.get("request", result.request_id)
            if row.get("result"):
                return
            if admitted:
                row["admitted"] = True
            key = self.sessions.finish(row, result)
            self.pool.release(key)
        self.signal_admission(result.request_id)

    async def cancel(self, request_id, *, expired=False):
        row = self.db.get("request", request_id)
        if not row.get("result"):
            try:
                await self._cancel(row, CancelRequest(expired=expired))
            except Exception:
                self.schedule_retry(request_id)
                raise

    async def _cancel(self, row, cancel):
        request_id = row["request_id"]
        cancel = record_cancellation(self.db, row, cancel)
        client = await self.pool.client(row["bucket_id"])
        try:
            snapshot = await client.cancel_snapshot(request_id, expired=cancel.expired)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            self.complete(cancel.outcome(request_id))
        else:
            self.complete(snapshot.execution_status or cancel.outcome(request_id), admitted=True)

    async def observe(self, row):
        client = await self.pool.client(row["bucket_id"])
        snapshot = await client.snapshot(row["request_id"])
        if status := snapshot.execution_status:
            self.complete(status)

    async def collect_bucket_results(self, bucket_id):
        """Collect durable terminal results before stopping an idle instance, even after lost callbacks."""
        for row in self.db.pending_in_bucket(bucket_id, admitted_only=True):
            await self.observe(row)

    async def _recover_request(self, row):
        rid = row["request_id"]
        try:
            key = request_session_key(row)
            async with self.session_locks.setdefault(key, asyncio.Lock()):
                current = self.db.get("request", rid)
                if not current.get("admitted") and not current.get("result") and not pending_cancellation(current):
                    # A Pod may have been replaced after placement. Resolve the original
                    # bucket again before retrying the same durable input ID.
                    await self.pool.ready(current["bucket_id"])
                    current = self.db.get("request", rid)
                await self._advance_request(current, recover=True)
        except Exception:
            self.schedule_retry(rid)
            log.warning("adapter request recovery pending request_id=%s", rid, exc_info=True)

    def schedule_retry(self, rid):
        self.retries.add(rid)
        self.retry_ready.set()

    async def recover(self):
        for row in self.db.pending_requests():
            self.schedule_retry(row["request_id"])
        while True:
            await self.retry_ready.wait()
            self.retry_ready.clear()
            batch, self.retries = self.retries, set()
            await asyncio.gather(*(self._recover_request(self.db.get("request", rid)) for rid in batch))
            if self.retries:
                await asyncio.sleep(1)


def create_app(config: ControlConfig) -> FastAPI:
    service = ControlService(config)
    pool = service.pool

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        reconciliation = asyncio.create_task(pool.run())
        recovery = asyncio.create_task(service.recover())
        try:
            yield
        finally:
            tasks = [reconciliation, recovery, *service.pending]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await pool.close()
            service.db.close()

    app = FastAPI(title="Agent bucket control", lifespan=lifespan)
    install_http_errors(app)
    app.state.service = service

    @app.exception_handler(WorkspaceError)
    async def workspace_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.get("/health/live")
    async def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready():
        return {"status": "ready", "connected_buckets": pool.connected_buckets()}

    @app.post("/internal/submit/{frontend_id}")
    async def submit(frontend_id: str, body: Inbound):
        return await service.submit(frontend_id, body)

    @app.post("/internal/buckets/{bucket_id}/result")
    async def bucket_result(bucket_id: str, result: ExecutionStatus, request: Request):
        bucket = service.db.get("bucket", bucket_id)
        token = request.headers.get("authorization", "")
        if not bucket or not bucket.get("password") or not secrets.compare_digest(
                token.encode(), ("Bearer " + bucket["password"]).encode()):
            raise HTTPException(401, "invalid bucket token")
        row = service.db.get("request", result.request_id)
        if not row or row["bucket_id"] != bucket_id:
            raise HTTPException(404, "request not assigned to bucket")
        service.complete(result, admitted=True)
        return {"status": "ok"}

    @app.post("/internal/workspaces/{frontend_id}/{user_id}/ensure")
    async def ensure_workspace(frontend_id: str, user_id: str, request: Request):
        import secrets
        key = config.workspace.api_key.get_secret_value()
        if not key or not secrets.compare_digest(request.headers.get("x-api-key", "").encode(), key.encode()):
            raise HTTPException(401, "invalid workspace key")
        service.require_frontend(frontend_id)
        return await register_workspace(config, service.db, Identity(frontend_id=frontend_id, user_id=user_id))

    @app.get("/internal/requests/{frontend_id}/{request_id}")
    async def query(frontend_id: str, request_id: str, wait_admission: bool = False):
        if wait_admission:
            return await service.wait_admission(frontend_id, request_id)
        return service.request(frontend_id, request_id)

    @app.post("/internal/requests/{frontend_id}/{request_id}/cancel")
    async def cancel(frontend_id: str, request_id: str):
        row = service.request(frontend_id, request_id)
        key = request_session_key(row)
        async with service.session_locks.setdefault(key, asyncio.Lock()):
            await service.cancel(request_id)
        return service.db.get("request", request_id)

    @app.get("/internal/buckets/{bucket_id}")
    async def bucket(bucket_id: str, for_output: bool = False):
        try:
            row = await pool.output_bucket(bucket_id) if for_output else pool.active_bucket(bucket_id)
        except BucketMissingError:
            row = None
        except (TimeoutError, httpx.HTTPError) as exc:
            raise HTTPException(503, "bucket temporarily unavailable") from exc
        if not row:
            raise HTTPException(404, "bucket not registered")
        return row


    return app
