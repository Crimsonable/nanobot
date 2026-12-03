from __future__ import annotations

import asyncio
import json
import secrets
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from agent_backend.models import Attachment
from agent_backend.protocol import (EVENT_PROFILE, PROTOCOL_VERSION, CancelRequest, ExecutionRequest,
    ProtocolError, Resources, RestoreSession, SessionSpec)
from agent_adapter.drivers import create_driver
from agent_adapter.service import AdapterService


def create_app(config, token, *, driver=None):
    if not token:
        raise ValueError("ADAPTER_TOKEN must be configured")
    callback_token = secrets.token_urlsafe(32)
    service = AdapterService(config, driver or create_driver(config, callback_token))

    @asynccontextmanager
    async def lifespan(app):
        try:
            await service.start()
            yield
        finally:
            await service.close()

    app = FastAPI(title="Agent Adapter", version=PROTOCOL_VERSION, lifespan=lifespan)
    app.state.service = service

    @app.middleware("http")
    async def authenticate(request, call_next):
        supplied = request.headers.get("authorization", "").removeprefix("Bearer ")
        callback = "/artifacts/" in request.url.path and request.method == "POST"
        valid = secrets.compare_digest(supplied.encode(), token.encode())
        if callback:
            valid = valid or secrets.compare_digest(supplied.encode(), callback_token.encode())
        if not valid:
            return JSONResponse({"error": {"code": "UNAUTHORIZED", "message": "invalid bucket token", "retryable": False}}, 401)
        return await call_next(request)

    @app.exception_handler(ProtocolError)
    async def protocol_error(request, exc):
        return JSONResponse({"error": {"code": exc.code, "message": str(exc), "retryable": exc.retryable}}, exc.status)

    @app.exception_handler(PermissionError)
    async def forbidden(request, exc):
        return JSONResponse({"error": {"code": "FORBIDDEN", "message": str(exc), "retryable": False}}, 403)

    @app.exception_handler(ValueError)
    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        # Never echo model credentials through validation input/errors.
        return JSONResponse({"error": {"code": "INVALID_REQUEST", "message": "invalid request or configuration", "retryable": False}}, 400)

    @app.exception_handler(httpx.HTTPError)
    async def unavailable(request, exc):
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 503
        status = status if status in {404, 409} else 503
        return JSONResponse({"error": {"code": "NOT_FOUND" if status == 404 else "BACKEND_UNAVAILABLE",
            "message": "backend operation unavailable", "retryable": status == 503}}, status)

    @app.get("/v1/health")
    async def health():
        ready = await service.driver.ready()
        return JSONResponse({"protocol_version": PROTOCOL_VERSION, "ready": ready}, 200 if ready else 503)

    @app.get("/v1/capabilities")
    async def capabilities():
        return {"protocol_version": PROTOCOL_VERSION, "event_profile": EVENT_PROFILE, **service.driver.capabilities}

    @app.get("/v1/status")
    async def status():
        return await service.status()

    @app.put("/v1/sessions/{sid}")
    async def ensure_session(sid: str, spec: SessionSpec):
        return await service.ensure_session(sid, spec)

    @app.get("/v1/sessions/{sid}")
    async def session(sid: str):
        return await service.session(sid)

    @app.post("/v1/sessions/{sid}/export")
    async def export_session(sid: str):
        async with service.session_locks.setdefault(sid, asyncio.Lock()):
            await service.session(sid)
            if service.session_pending(sid):
                raise ProtocolError("SESSION_BUSY", "session has uncollected requests")
            return await service.driver.export_session(sid)

    async def archive_operation(sid, body, operation):
        if sid != body.archive.session_id:
            raise ValueError("archive session ID mismatch")
        service.check_scope(SessionSpec(owner=body.archive.owner, workspace=body.workspace))
        async with service.session_locks.setdefault(sid, asyncio.Lock()):
            if service.session_pending(sid):
                raise ProtocolError("SESSION_BUSY", "session has uncollected requests")
            await getattr(service.driver, operation)(body.archive, body.workspace)
        return {"verified": True, "digest": body.archive.digest}

    @app.post("/v1/sessions/{sid}/import")
    async def import_session(sid: str, body: RestoreSession):
        return await archive_operation(sid, body, "import_session")

    @app.post("/v1/sessions/{sid}/verify")
    async def verify_session(sid: str, body: RestoreSession):
        return await archive_operation(sid, body, "verify_session")

    @app.post("/v1/sessions/{sid}/delete")
    async def delete_session(sid: str, body: RestoreSession):
        return await archive_operation(sid, body, "delete_session")

    @app.put("/v1/requests/{rid}")
    async def submit(rid: str, body: ExecutionRequest):
        return await service.submit(rid, body)

    @app.get("/v1/requests/{rid}")
    async def query(rid: str):
        return await service.refresh_title(rid)

    @app.post("/v1/requests/{rid}/cancel")
    async def cancel(rid: str, body: CancelRequest):
        return await service.cancel(rid, body.expired)

    @app.post("/v1/requests/{rid}/collected")
    async def collected(rid: str):
        return service.collected(rid)

    @app.get("/v1/requests/{rid}/events")
    async def events(rid: str, after: int = 0):
        if after < 0:
            raise ValueError("negative cursor")
        return {"events": service.events(rid, after), "last_sequence": service.last_sequence(rid)}

    @app.get("/v1/requests/{rid}/events/stream")
    async def stream(rid: str, request: Request, after: int = 0):
        service.record(rid)
        cursor = int(request.headers.get("last-event-id", str(after)))
        if cursor < 0:
            raise ValueError("negative cursor")

        async def iterate():
            current, heartbeat = cursor, time.monotonic()
            while True:
                for frame in service.events(rid, current):
                    current = frame["sequence"]
                    yield f'id: {current}\nevent: {frame["event"]}\ndata: {json.dumps(frame["data"], ensure_ascii=False)}\n\n'
                if service.record(rid).get("result") and current >= service.last_sequence(rid):
                    return
                if time.monotonic() - heartbeat >= 15:
                    yield ": ping\n\n"
                    heartbeat = time.monotonic()
                await asyncio.sleep(0.1)
        return StreamingResponse(iterate(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.put("/v1/configuration")
    async def configure(resources: Resources):
        # Persist per-bucket overrides. Frontend resource files remain read-only mounts.
        service.db.put("configuration", "resources", resources.model_dump(mode="json"))
        await service.driver.configure(resources)
        return {"applied": True}

    @app.post("/v1/requests/{rid}/artifacts/{attachment_id}")
    async def artifact(rid: str, attachment_id: str, request: Request):
        row = service.record(rid)
        root = request.headers.get("x-root-session-id")
        if root != row["submit"]["session_id"]:
            raise PermissionError("attachment session mismatch")
        if row.get("result") or row.get("cancel_requested") or row["submit"]["deadline_at"] <= time.time():
            raise ProtocolError("REQUEST_CLOSED", "request no longer accepts attachments")
        size = 0

        async def chunks():
            nonlocal size
            async for chunk in request.stream():
                size += len(chunk)
                if size > config.limits.file_bytes:
                    raise ProtocolError("ATTACHMENT_TOO_LARGE", "attachment exceeds limit", 413)
                yield chunk
        frontend = row["submit"]["identity"]["frontend_id"]
        path = "/internal/attachments/" + "/".join(quote(s, safe="") for s in (frontend, rid, attachment_id))
        async with httpx.AsyncClient(base_url=config.gateway_url, trust_env=False, timeout=180) as http:
            response = await http.post(path, params=dict(request.query_params), content=chunks(),
                headers={"x-bucket-id": config.bucket_id, "x-root-session-id": root,
                    "x-adapter-token": token, "content-type": "application/octet-stream"})
            response.raise_for_status()
            value = Attachment.model_validate(response.json()).model_dump(mode="json")
            if value["attachment_id"] != attachment_id:
                raise ProtocolError("ARTIFACT_MISMATCH", "attachment identity mismatch", 503, retryable=True)
        async with service.locks.setdefault(rid, asyncio.Lock()):
            row = service.record(rid)
            artifacts = {a["attachment_id"]: a for a in row["artifacts"]}
            artifacts[attachment_id] = value
            service.db.put("request", rid, {**row, "artifacts": list(artifacts.values())})
        return value

    return app
