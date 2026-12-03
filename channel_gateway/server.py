from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from agent_backend.config import ControlConfig, GatewaySettings
from agent_backend.ingress import Inbound
from agent_backend.journal import Journal
from agent_backend.models import Identity, Result, digest, uid
from agent_backend.request_model import RequestModelStore, protect_model_validation
from channel_gateway.artifact_service import ArtifactService
from channel_gateway.channel_service import ChannelService
from channel_gateway.event_stream import RequestStreams
from channel_gateway.backend import BackendGateway
from channel_gateway.workspace_jobs import WorkspaceJobs
from channel_gateway.workspace_routes import install_workspace_routes
from channel_gateway.workspace_service import WorkspaceService

log = logging.getLogger(__name__)


class ControlClient:
    def __init__(self, settings: GatewaySettings):
        self.http = httpx.AsyncClient(base_url=settings.control_url, timeout=180, trust_env=False)

    async def call(self, method, path, **kwargs):
        response = await self.http.request(method, path, **kwargs)
        if response.status_code < 500 and response.is_error:
            raise HTTPException(response.status_code, response.json().get("detail", "control rejected request"))
        response.raise_for_status()
        return response.json()

    async def submit(self, frontend, body):
        return await self.call("POST", f"/internal/submit/{quote(frontend, safe='')}", json=body)

    async def ensure_workspace(self, frontend, user, api_key):
        return await self.call("POST", f"/internal/workspaces/{quote(frontend, safe='')}/{quote(user, safe='')}/ensure",
                               headers={"X-API-Key": api_key})

    async def request(self, frontend, request_id):
        return await self.call("GET", f"/internal/requests/{quote(frontend, safe='')}/{quote(request_id, safe='')}")

    async def cancel(self, frontend, request_id):
        return await self.call("POST", f"/internal/requests/{quote(frontend, safe='')}/{quote(request_id, safe='')}/cancel")

    async def bucket(self, bucket_id):
        return await self.call("GET", f"/internal/buckets/{quote(bucket_id, safe='')}")

    async def collected(self, frontend, request_id, result):
        return await self.call("POST", f"/internal/requests/{quote(frontend, safe='')}/{quote(request_id, safe='')}/collected", json=result)

    async def close(self):
        await self.http.aclose()


class GatewayService:
    def __init__(self, config: ControlConfig, settings: GatewaySettings, channels=None, control=None):
        self.config, self.settings = config, settings
        self.db = Journal(settings.state_root / "gateway.sqlite")
        self.request_models = RequestModelStore(settings.state_root)
        self.streams = RequestStreams(self.db)
        self.channels = channels or ChannelService(config)
        self.artifacts = ArtifactService(config, self.db, self.channels)
        self.control = control or ControlClient(settings)
        self.delivery_ready = asyncio.Event()
        self.completed: dict[str, asyncio.Event] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.backend = BackendGateway(self)
        self.workspaces = WorkspaceService(self)
        self.workspace_jobs = WorkspaceJobs(self.workspaces)

    def require_frontend(self, frontend):
        if frontend not in self.config.frontends:
            raise HTTPException(404, "frontend is not registered")

    async def submit(self, frontend_id, inbound: Inbound, sync=False):
        self.require_frontend(frontend_id)
        if inbound.stream and (not sync or self.config.frontends[frontend_id].provider != "web"):
            raise HTTPException(400, "stream is only supported by the Web inbound-sync endpoint")
        request_id = inbound.request_id or uid("req_")
        inbound = inbound.model_copy(update={"request_id": request_id})
        original = inbound
        previous_fingerprint = digest({"frontend": frontend_id, "input": original.wire(), "sync": sync})
        inbound = inbound.model_copy(update={"metadata": {**inbound.metadata,
            "provider": self.config.frontends[frontend_id].provider, "frontend_id": frontend_id}})
        fingerprint = digest({"frontend": frontend_id, "input": inbound.wire(), "sync": sync})
        async with self.locks.setdefault(request_id, asyncio.Lock()):
            row = self.db.get("request", request_id)
            legacy_match = row and row.get("legacy_hash") == digest({
                "identity": {"frontend_id": frontend_id, "user_id": inbound.user_id},
                "input": original.wire(exclude={"request_id"}), "sync": sync})
            if row and row["hash"] not in {fingerprint, previous_fingerprint} and not legacy_match:
                raise HTTPException(409, "request_id already used for different input")
            if not row:
                model_ref = self.request_models.save(request_id, inbound.model_override) if inbound.model_override else None
                row = {"request_id": request_id, "hash": fingerprint, "frontend_id": frontend_id,
                       "input": inbound.model_dump(exclude={"model_override"}), "metadata": inbound.metadata, "chat_id": inbound.chat_id,
                       "submit": {"identity": {"frontend_id": frontend_id, "user_id": inbound.user_id}},
                       "sync": sync, "status": "queued", "delivery": "pending", "bucket_id": ""}
                if model_ref:
                    row["model_config_ref"] = model_ref
                with self.db.transaction():
                    self.db.put("request", request_id, row)
                    if inbound.stream:
                        self.streams.append(request_id, "gateway.start", {
                            "version": 1, "request_id": request_id, "frontend_id": frontend_id,
                            "user_id": inbound.user_id, "chat_id": inbound.chat_id})
            if "rejected" in row:
                raise HTTPException(409, row["rejected"])
            if not row["bucket_id"]:
                try:
                    await self.dispatch(row)
                except httpx.HTTPError:
                    log.warning("submission durable; retrying request_id=%s", request_id)
            return self.db.get("request", request_id)

    async def dispatch(self, row):
        body = dict(row["input"])
        if row.get("model_config_ref"):
            body["model_config"] = self.request_models.load(row["model_config_ref"]).wire()
        from channel_gateway.attachments import attachment_from_content_url
        auto = attachment_from_content_url(body["content"], self.config.frontends[row["frontend_id"]].attachment_url_prefix)
        if auto and not any((a.get("url") if isinstance(a, dict) else a) == auto["url"] for a in body["attachments"]):
            body["attachments"] = [*body["attachments"], auto]
        try:
            remote = await self.control.submit(row["frontend_id"], body)
        except HTTPException as exc:
            # Definitive rejection: never retry it as an uncertain transport failure.
            latest = self.db.get("request", row["request_id"])
            self.db.put("request", row["request_id"], {**latest, "rejected": exc.detail})
            self.streams.notify(row["request_id"])
            raise
        latest = self.db.get("request", row["request_id"])
        self.db.put("request", row["request_id"], {**latest, "bucket_id": remote["bucket_id"],
                    "submit": remote["submit"]})
        await self.forward_cancel(row["request_id"])
        self.backend.watch(row["request_id"])

    async def forward_cancel(self, request_id):
        row = self.db.get("request", request_id)
        if row.get("cancel_requested") and not row.get("cancel_forwarded") and row["bucket_id"] and not row.get("result"):
            await self.control.cancel(row["frontend_id"], request_id)
            latest = self.db.get("request", request_id)
            self.db.put("request", request_id, {**latest, "cancel_forwarded": True})

    async def recover_submissions(self):
        while True:
            for row in self.db.records("request"):
                if "rejected" not in row and (not row.get("result") or not row.get("output_collected")):
                    try:
                        async with self.locks.setdefault(row["request_id"], asyncio.Lock()):
                            latest = self.db.get("request", row["request_id"])
                            if not latest["bucket_id"]:
                                await self.dispatch(latest)
                            else:
                                await self.forward_cancel(row["request_id"])
                                self.backend.watch(row["request_id"])
                    except Exception:
                        log.warning("gateway submission pending request_id=%s", row["request_id"])
            await asyncio.sleep(1)

    def finish(self, request_id: str, result: Result):
        row = self.db.get("request", request_id)
        if row.get("result"):
            return
        with self.db.transaction():
            finished = {**row, "status": result.status, "result": result.model_dump(mode="json")}
            self.db.put("request", request_id, finished)
            if row["input"].get("stream"):
                self.streams.append(request_id, "gateway.result", self.response(finished))
        self.delivery_ready.set()
        self.completed.setdefault(request_id, asyncio.Event()).set()

    async def query(self, frontend, request_id):
        self.require_frontend(frontend)
        row = self.db.get("request", request_id)
        if not row or row["frontend_id"] != frontend:
            raise HTTPException(404, "request not found")
        if not row.get("result") and row["bucket_id"]:
            self.backend.watch(request_id)
        elif row.get("result") and not row.get("session_title"):
            try:
                await self.backend.refresh_title(row)
            except (httpx.HTTPError, HTTPException, TimeoutError):
                log.debug("session title unavailable request_id=%s", request_id)
            row = self.db.get("request", request_id)
        return row

    async def upload_request(self, frontend, request_id, bucket_id, root_session):
        self.require_frontend(frontend)
        row = self.db.get("request", request_id)
        if not row or row["frontend_id"] != frontend:
            raise HTTPException(404, "request not found")
        if not root_session:
            raise PermissionError("root session is required")
        remote = await self.control.request(frontend, request_id)
        if remote["bucket_id"] != bucket_id or remote["submit"].get("session_id") != root_session:
            raise PermissionError("attachment request/session ownership mismatch")
        row = self.db.get("request", request_id)  # Cancellation may arrive during the CU query.
        if (row.get("result") or remote.get("result") or row.get("cancel_requested")
                or remote["submit"]["deadline_at"] <= time.time()):
            raise HTTPException(409, "request is no longer accepting attachments")
        return {**row, "submit": remote["submit"], "bucket_id": bucket_id}

    @staticmethod
    def response(row):
        identity = row["submit"]["identity"]
        return {"request_id": row["request_id"], "status": row["status"], **identity,
                "chat_id": row["chat_id"], "bucket_id": row["bucket_id"],
                "session_title": row.get("session_title"),
                "identity_id": Identity.model_validate(identity).identity_id, "metadata": row["metadata"],
                "delivery_state": row["delivery"], **(row.get("result") or {})}


    async def dispatch_channel(self, frontend_id: str, payload: dict) -> None:
        event = payload.get("event") or {}
        metadata = event.get("metadata") or {}
        message_id = metadata.get("message_id")
        request_id = "req_" + digest([frontend_id, event.get("user_id"), event.get("chat_id"), message_id]) if message_id else None
        try:
            await self.submit(frontend_id, Inbound(user_id=event["user_id"],
                chat_id=event.get("chat_id"), content=event.get("content") or "",
                attachments=event.get("attachments") or [], metadata=metadata, request_id=request_id))
        except Exception:
            log.exception("subscribe dispatch failed frontend_id=%s chat_id=%s",
                          frontend_id, event.get("chat_id"))
            # The HTTP subscriber must see the failure rather than acknowledging lost input.
            raise

    async def deliveries(self) -> None:
        # A crash after sending but before saving success is ambiguous. Never blindly resend.
        for row in self.db.records("request"):
            if row["delivery"] == "sending":
                self.db.put("request", row["request_id"], {**row, "delivery": "unknown"})
        while True:
            self.delivery_ready.clear()
            for row in self.db.records("request"):
                if row["sync"] or not row.get("result") or row["delivery"] != "pending":
                    continue
                result = Result.model_validate(row["result"])
                if result.status == "cancelled" or not (result.content or result.attachments):
                    self.db.put("request", row["request_id"], {**row, "delivery": "skipped"})
                    continue
                self.db.put("request", row["request_id"], {**row, "delivery": "sending"})
                try:
                    await self.channels.deliver(row, result)
                    status = "sent"
                except Exception:
                    log.exception("channel delivery uncertain request_id=%s", row["request_id"])
                    status = "unknown"
                latest = self.db.get("request", row["request_id"])
                self.db.put("request", row["request_id"], {**latest, "delivery": status})
            await self.delivery_ready.wait()


def create_app(config: ControlConfig, settings: GatewaySettings, channels=None, control=None):
    service = GatewayService(config, settings, channels, control)

    @asynccontextmanager
    async def lifespan(app):
        await service.workspace_jobs.start()
        await service.channels.start(service.dispatch_channel)
        tasks = [asyncio.create_task(service.deliveries()), asyncio.create_task(service.recover_submissions())]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await service.workspace_jobs.close()
            await service.backend.close()
            await service.channels.stop()
            await service.control.close()
            service.db.close()

    app = FastAPI(title="Channel gateway", lifespan=lifespan)
    if config.workspace.cors_origins:
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(CORSMiddleware, allow_origins=config.workspace.cors_origins,
            allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["X-API-Key", "Content-Type", "Range", "If-Range", "If-None-Match"],
            expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "ETag", "Accept-Ranges"])
    install_workspace_routes(app, service.workspaces, service.workspace_jobs)
    protect_model_validation(app)
    app.state.service = service

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": str(exc)[:500]}, status_code=400)

    @app.exception_handler(httpx.HTTPError)
    async def unavailable(request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "control unavailable; accepted requests remain queued"}, status_code=503)

    @app.exception_handler(PermissionError)
    async def forbidden(request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "operation is not permitted"}, status_code=403)

    @app.post("/internal/attachments/{frontend_id}/{request_id}/{attachment_id}")
    async def upload_attachment(frontend_id: str, request_id: str, attachment_id: str,
                                filename: str, sha256: str, request: Request,
                                content_type: str = "application/octet-stream"):
        service.require_frontend(frontend_id)
        bucket_id = request.headers.get("x-bucket-id", "")
        if not bucket_id:
            raise PermissionError("bucket identity is required")
        root_session = request.headers.get("x-root-session-id", "")
        row = await service.upload_request(frontend_id, request_id, bucket_id, root_session)
        bucket = await service.control.bucket(bucket_id)
        import secrets
        expected = ((bucket or {}).get("adapter") or {}).get("token", "")
        if not expected or not secrets.compare_digest(request.headers.get("x-adapter-token", "").encode(), expected.encode()):
            raise HTTPException(401, "invalid adapter token")
        provider = config.frontends[frontend_id].provider
        log.info("attachment_upload stage=gateway event=start frontend_id=%s request_id=%s attachment_id=%s provider=%s filename=%r content_type=%r file_limit_bytes=%d",
                 frontend_id, request_id, attachment_id, provider, filename, content_type, config.limits.file_bytes)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > config.limits.file_bytes:
                log.warning("attachment_upload stage=gateway event=rejected reason=file_limit frontend_id=%s request_id=%s attachment_id=%s received_bytes=%d file_limit_bytes=%d http_status=413",
                            frontend_id, request_id, attachment_id, len(data) + len(chunk), config.limits.file_bytes)
                raise HTTPException(413, "attachment exceeds limit")
            data.extend(chunk)
        log.info("attachment_upload stage=gateway event=received frontend_id=%s request_id=%s attachment_id=%s provider=%s file_bytes=%d sha256=%s",
                 frontend_id, request_id, attachment_id, provider, len(data), sha256)
        try:
            result = await service.artifacts.upload(row, attachment_id, bytes(data), filename, content_type, sha256)
        except (ValueError, PermissionError):
            raise
        except Exception:
            log.exception("attachment_upload stage=gateway event=failed frontend_id=%s request_id=%s attachment_id=%s provider=%s file_bytes=%d",
                          frontend_id, request_id, attachment_id, provider, len(data))
            raise HTTPException(502, "channel attachment upload failed") from None
        await service.upload_request(frontend_id, request_id, bucket_id, root_session)
        service.artifacts.attach(row, result)
        log.info("attachment_upload stage=gateway event=completed frontend_id=%s request_id=%s attachment_id=%s provider=%s file_bytes=%d",
                 frontend_id, request_id, attachment_id, provider, len(data))
        return result.model_dump(mode="json")

    @app.get("/health/live")
    @app.get("/health/ready")
    async def health():
        return {"status": "ready"}

    @app.post("/inbound/{frontend_id}")
    async def inbound(frontend_id: str, body: Inbound):
        return service.response(await service.submit(frontend_id, body))

    @app.post("/inbound-sync/{frontend_id}")
    async def inbound_sync(frontend_id: str, body: Inbound, request: Request):
        cursor = request.headers.get("last-event-id")
        after = 0
        if cursor is not None:
            if not body.stream or not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 19:
                raise HTTPException(400, "Last-Event-ID requires stream=true and a nonnegative integer")
            after = int(cursor)
            existing = service.db.get("request", body.request_id) if body.request_id else None
            if not existing or existing["frontend_id"] != frontend_id:
                raise HTTPException(404, "stream request not found; resume requires its request_id")
            if after > service.streams.last_seq(body.request_id):
                raise HTTPException(400, "Last-Event-ID exceeds the request stream")
        row = await service.submit(frontend_id, body, sync=True)
        if body.stream:
            return StreamingResponse(
                service.streams.iterate(row["request_id"], after, config.limits.request_seconds),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        ready = service.completed.setdefault(row["request_id"], asyncio.Event())
        if not row.get("result"):
            try:
                await asyncio.wait_for(ready.wait(), config.limits.request_seconds)
            except TimeoutError:
                raise HTTPException(504, {"request_id": row["request_id"], "error": "reply timeout"}) from None
        return service.response(service.db.get("request", row["request_id"]))

    @app.get("/requests/{frontend_id}/{request_id}")
    async def query(frontend_id: str, request_id: str):
        return service.response(await service.query(frontend_id, request_id))

    @app.post("/requests/{frontend_id}/{request_id}/cancel")
    async def cancel(frontend_id: str, request_id: str):
        service.require_frontend(frontend_id)
        row = service.db.get("request", request_id)
        if not row or row["frontend_id"] != frontend_id:
            raise HTTPException(404, "request not found")
        service.db.put("request", request_id, {**row, "cancel_requested": True})
        try:
            await service.forward_cancel(request_id)
        except httpx.HTTPError:
            log.warning("cancellation durable; retrying request_id=%s", request_id)
        return service.response(service.db.get("request", request_id))

    @app.post("/subscribe/{frontend_id}")
    async def subscribe(frontend_id: str, request: Request):
        from types import SimpleNamespace
        parser = service.channels.parsers.get(frontend_id)
        if parser is None or not parser.supports_subscribe():
            raise HTTPException(404, "subscription not available")
        value, payload = parser.process_subscribe_form(SimpleNamespace(**await request.json()))
        if payload is not None:
            await service.dispatch_channel(frontend_id, payload)
        return value

    return app
