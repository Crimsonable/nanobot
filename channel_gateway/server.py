from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request

from agent_backend.config import ControlConfig, GatewaySettings
from agent_backend.ingress import Inbound
from agent_backend.journal import Journal
from agent_backend.models import Identity, Result, uid
from agent_backend.request_model import protect_model_validation
from channel_gateway.artifact_service import ArtifactService
from channel_gateway.channel_service import ChannelService
from channel_gateway.intake_queue import IntakeQueue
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

    async def close(self):
        await self.http.aclose()


class GatewayService:
    """Forward calls; retain only the context of currently running responses."""
    def __init__(self, config: ControlConfig, settings: GatewaySettings, channels=None, control=None):
        self.config, self.settings = config, settings
        # This journal belongs to file operations and upload receipts, not agent requests.
        self.db = Journal(settings.state_root / "gateway.sqlite")
        self.channels = channels or ChannelService(config)
        self.artifacts = ArtifactService(config, self.db, self.channels)
        self.control = control or ControlClient(settings)
        self.intake = IntakeQueue(self.forward, settings.queue_capacity, settings.queue_workers)
        self.tasks = set()
        self.backend = BackendGateway(self)
        self.workspaces = WorkspaceService(self)
        self.workspace_jobs = WorkspaceJobs(self.workspaces)

    def require_frontend(self, frontend):
        if frontend not in self.config.frontends:
            raise HTTPException(404, "frontend is not registered")

    async def forward(self, frontend, body):
        return await self.control.submit(frontend, body)

    @staticmethod
    def context(remote):
        submit = remote["submit"]
        return {"request_id": remote["request_id"], "frontend_id": submit["identity"]["frontend_id"],
            "chat_id": submit["chat_id"], "metadata": submit.get("metadata", {}),
            "bucket_id": remote["bucket_id"], "status": remote["status"], "submit": submit}

    async def submit(self, frontend_id, inbound: Inbound, sync=False):
        self.require_frontend(frontend_id)
        if inbound.stream and (not sync or self.config.frontends[frontend_id].provider != "web"):
            raise HTTPException(400, "stream is only supported by the Web inbound-sync endpoint")
        inbound = inbound.model_copy(update={"request_id": inbound.request_id or uid("req_"),
            "metadata": {**inbound.metadata, "provider": self.config.frontends[frontend_id].provider,
                         "frontend_id": frontend_id}})
        body = inbound.wire()
        from channel_gateway.attachments import attachment_from_content_url
        auto = attachment_from_content_url(body["content"], self.config.frontends[frontend_id].attachment_url_prefix)
        if auto and not any((a.get("url") if isinstance(a, dict) else a) == auto["url"] for a in body["attachments"]):
            body["attachments"] = [*body["attachments"], auto]
        remote = await self.intake.put(frontend_id, body)
        row = self.context(remote)
        if not sync:
            task = asyncio.create_task(self.deliver(row))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        return row

    async def wait(self, row):
        async with asyncio.timeout(self.config.limits.request_seconds):
            while True:
                result = await self.backend.poll(row)
                if result is not None:
                    row.update(status=result.status, result=result.model_dump(mode="json"))
                    return self.response(row)
                await asyncio.sleep(0.5)

    async def deliver(self, row):
        try:
            await self.wait(row)
            result = Result.model_validate(row["result"])
            if result.status != "cancelled" and (result.content or result.attachments):
                await self.channels.deliver(row, result)
        except Exception:
            log.exception("channel response failed request_id=%s", row["request_id"])

    async def query(self, frontend, request_id):
        self.require_frontend(frontend)
        row = self.context(await self.control.request(frontend, request_id))
        row["_query"] = True
        result = await self.backend.poll(row)
        if result is not None:
            row.update(status=result.status, result=result.model_dump(mode="json"))
        return row

    async def upload_request(self, frontend, request_id, bucket_id, root_session):
        self.require_frontend(frontend)
        if not root_session:
            raise PermissionError("root session is required")
        remote = await self.control.request(frontend, request_id)
        if remote["bucket_id"] != bucket_id or remote["submit"].get("session_id") != root_session:
            raise PermissionError("attachment request/session ownership mismatch")
        if (remote.get("result") or remote.get("cancel_requested")
                or remote["submit"]["deadline_at"] <= time.time()):
            raise HTTPException(409, "request is no longer accepting attachments")
        return self.context(remote)

    @staticmethod
    def response(row):
        identity = row["submit"]["identity"]
        return {"request_id": row["request_id"], "status": row["status"], **identity,
                "chat_id": row["chat_id"], "bucket_id": row["bucket_id"],
                "session_title": row.get("session_title"),
                "identity_id": Identity.model_validate(identity).identity_id, "metadata": row["metadata"],
                **(row.get("result") or {})}

    async def dispatch_channel(self, frontend_id: str, payload: dict) -> None:
        event = payload.get("event") or {}
        try:
            await self.submit(frontend_id, Inbound(user_id=event["user_id"],
                chat_id=event.get("chat_id"), content=event.get("content") or "",
                attachments=event.get("attachments") or [], metadata=event.get("metadata") or {}))
        except Exception:
            log.exception("subscribe dispatch failed frontend_id=%s chat_id=%s",
                          frontend_id, event.get("chat_id"))
            raise

    async def close(self):
        await self.intake.close()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.workspace_jobs.close()
        await self.backend.close()
        await self.channels.stop()
        await self.control.close()
        self.db.close()


def create_app(config: ControlConfig, settings: GatewaySettings, channels=None, control=None):
    service = GatewayService(config, settings, channels, control)

    @asynccontextmanager
    async def lifespan(app):
        await service.workspace_jobs.start()
        await service.channels.start(service.dispatch_channel)
        try:
            yield
        finally:
            await service.close()

    app = FastAPI(title="Channel gateway", lifespan=lifespan)
    if config.workspace.cors_origins:
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(CORSMiddleware, allow_origins=config.workspace.cors_origins,
            allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["X-API-Key", "Content-Type", "Range", "If-Range", "If-None-Match", "Last-Event-ID"],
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
        return JSONResponse({"detail": "upstream unavailable"}, status_code=503)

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
        if body.stream and "last-event-id" in request.headers:
            service.require_frontend(frontend_id)
            if not body.request_id:
                raise HTTPException(400, "request_id is required to reconnect")
            row = service.context(await service.control.request(frontend_id, body.request_id))
        else:
            row = await service.submit(frontend_id, body, sync=True)
        if body.stream:
            return await service.backend.stream(row, request)
        try:
            return await service.wait(row)
        except TimeoutError:
            raise HTTPException(504, {"request_id": row["request_id"], "error": "reply timeout"}) from None

    @app.get("/requests/{frontend_id}/{request_id}/events")
    async def events(frontend_id: str, request_id: str, request: Request):
        service.require_frontend(frontend_id)
        row = service.context(await service.control.request(frontend_id, request_id))
        return await service.backend.stream(row, request)

    @app.get("/requests/{frontend_id}/{request_id}")
    async def query(frontend_id: str, request_id: str):
        return service.response(await service.query(frontend_id, request_id))

    @app.post("/requests/{frontend_id}/{request_id}/cancel")
    async def cancel(frontend_id: str, request_id: str):
        service.require_frontend(frontend_id)
        remote = await service.control.cancel(frontend_id, request_id)
        return service.response(service.context(remote))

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
