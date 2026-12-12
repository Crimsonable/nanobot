from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from agent_adapter.drivers import create_driver
from agent_adapter.service import AdapterService
from agent_backend.attachments import attachment_chunks
from agent_backend.models import Attachment
from agent_backend.protocol import (
    EVENT_PROFILE,
    PROTOCOL_VERSION,
    CancelRequest,
    ExecutionRequest,
    ProtocolError,
    Resources,
    RestoreSession,
    SessionSpec,
)
from agent_backend.workspace_models import WorkspaceError


def _error_response(status, code, message, *, retryable=False):
    return JSONResponse({"error": {"code": code, "message": message, "retryable": retryable}}, status)


def _replay_cursor(value):
    cursor = int(value)
    if cursor < 0:
        raise ValueError("negative cursor")
    return cursor


def create_app(config, token, *, driver=None):
    if not token:
        raise ValueError("ADAPTER_TOKEN must be configured")
    callback_token = secrets.token_urlsafe(32)
    async def report_result(result):
        async with httpx.AsyncClient(base_url=config.control_url, trust_env=False, timeout=15) as control:
            response = await control.post(f"/internal/buckets/{config.bucket_id}/result",
                headers={"Authorization": "Bearer " + token}, json=result)
            response.raise_for_status()

    service = AdapterService(config, driver or create_driver(config, callback_token), report_result=report_result)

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
            return _error_response(401, "UNAUTHORIZED", "invalid bucket token")
        return await call_next(request)

    @app.exception_handler(ProtocolError)
    async def protocol_error(request, exc):
        return _error_response(exc.status, exc.code, str(exc), retryable=exc.retryable)

    @app.exception_handler(PermissionError)
    async def forbidden(request, exc):
        return _error_response(403, "FORBIDDEN", str(exc))

    @app.exception_handler(WorkspaceError)
    async def workspace_error(request, exc):
        return _error_response(exc.status, "PROJECT_DIRECTORY", str(exc), retryable=exc.body["retryable"])

    @app.exception_handler(ValueError)
    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        # Never echo model credentials through validation input/errors.
        return _error_response(400, "INVALID_REQUEST", "invalid request or configuration")

    @app.exception_handler(httpx.HTTPError)
    async def unavailable(request, exc):
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 503
        status = status if status in {404, 409} else 503
        code = "NOT_FOUND" if status == 404 else "BACKEND_UNAVAILABLE"
        return _error_response(status, code, "backend operation unavailable", retryable=status == 503)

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
                raise ProtocolError("SESSION_BUSY", "session has pending requests")
            return await service.driver.export_session(sid)

    async def archive_operation(sid, body, operation):
        if sid != body.archive.session_id:
            raise ValueError("archive session ID mismatch")
        async with service.session_locks.setdefault(sid, asyncio.Lock()):
            await service.check_scope(SessionSpec(owner=body.archive.owner, workspace=body.workspace))
            if service.session_pending(sid):
                raise ProtocolError("SESSION_BUSY", "session has pending requests")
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
        return service.snapshot(rid)

    @app.post("/v1/requests/{rid}/cancel")
    async def cancel(rid: str, body: CancelRequest):
        return await service.cancel(rid, body.expired)

    @app.get("/v1/requests/{rid}/events")
    async def events(rid: str, after: int = 0):
        return {"events": service.events(rid, _replay_cursor(after)), "last_sequence": service.last_sequence(rid)}

    @app.get("/v1/requests/{rid}/events/stream")
    async def stream(rid: str, request: Request, after: int = 0):
        service.db.require_request(rid)
        cursor = _replay_cursor(request.headers.get("last-event-id", after))
        initial = cursor == 0 and request.headers.get("x-gateway-initial-stream") == "1"
        return StreamingResponse(service.stream_events(rid, cursor, initial=initial),
            media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.put("/v1/configuration")
    async def configure(resources: Resources):
        # Persist per-bucket overrides. Frontend resource files remain read-only mounts.
        service.db.put("configuration", "resources", resources.model_dump(mode="json"))
        await service.driver.configure(resources)
        return {"applied": True}

    @app.post("/v1/requests/{rid}/artifacts/{attachment_id}")
    async def artifact(rid: str, attachment_id: str, request: Request):
        root = request.headers.get("x-root-session-id")
        row = service.artifact_request(rid, root)
        frontend = row["submit"]["identity"]["frontend_id"]
        path = "/internal/attachments/" + "/".join(quote(s, safe="") for s in (frontend, rid, attachment_id))
        async with httpx.AsyncClient(base_url=config.gateway_url, trust_env=False, timeout=180) as http:
            response = await http.post(path, params=dict(request.query_params),
                content=attachment_chunks(request.stream(), config.limits.file_bytes),
                headers={"x-bucket-id": config.bucket_id, "x-root-session-id": root,
                    "x-adapter-token": token, "content-type": "application/octet-stream"})
            response.raise_for_status()
            attachment = Attachment.model_validate(response.json())
            if attachment.attachment_id != attachment_id:
                raise ProtocolError("ARTIFACT_MISMATCH", "attachment identity mismatch", 503, retryable=True)
        return await service.register_artifact(rid, root, attachment)

    return app
