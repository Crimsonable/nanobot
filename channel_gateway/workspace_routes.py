"""All public workspace endpoints carry frontend_id and user_id in their URL."""

from __future__ import annotations

import secrets
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.security import APIKeyHeader
from starlette.background import BackgroundTask

from agent_backend.models import Identity
from agent_backend.workspace_models import (
    ArchiveCreate,
    DirectoryCreate,
    RenameEntry,
    UploadCreate,
    WorkspaceError,
)
from agent_backend.workspace_storage import content_type, version


def install_workspace_routes(app, service, jobs):
    api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

    async def identity(frontend_id: str, user_id: str, supplied: str = Depends(api_key_header)):
        key = service.settings.api_key.get_secret_value()
        if not key or not secrets.compare_digest((supplied or "").encode(), key.encode()):
            raise WorkspaceError("INVALID_API_KEY", "workspace key is missing or incorrect", 401)
        if frontend_id not in service.gateway.config.frontends:
            raise WorkspaceError("FRONTEND_NOT_FOUND", "frontend is not registered", 404)
        if not user_id.strip() or len(user_id) > 500:
            raise WorkspaceError(
                "INVALID_USER", "user_id must be nonempty and at most 500 characters"
            )
        return Identity(frontend_id=frontend_id, user_id=user_id)

    router = APIRouter(
        prefix="/api/v1/frontends/{frontend_id}/users/{user_id}/workspace",
        tags=["workspace"],
        dependencies=[Depends(identity)],
    )

    @app.exception_handler(WorkspaceError)
    async def workspace_error(request, exc):
        return JSONResponse({"error": exc.body}, status_code=exc.status)

    @router.post("/ensure")
    async def ensure(owner: Identity = Depends(identity)):
        return await service.ensure(owner)

    @router.get("/entries")
    async def entries(
        parent_id: str = Query(min_length=1, max_length=8192),
        page_size: int = Query(100, ge=1, le=200),
        cursor: str = Query("", max_length=2048),
        owner: Identity = Depends(identity),
    ):
        return await service.listing(owner, parent_id, page_size, cursor)

    @router.get("/search")
    async def search(
        q: str = Query(min_length=1, max_length=255),
        page_size: int = Query(100, ge=1, le=200),
        cursor: str = Query("", max_length=2048),
        owner: Identity = Depends(identity),
    ):
        return await service.listing(owner, "root", page_size, cursor, query=q)

    @router.post("/directories", status_code=201)
    async def directory(body: DirectoryCreate, owner: Identity = Depends(identity)):
        return await service.mkdir(owner, body)

    @router.patch("/entries/{entry_id}")
    async def rename(entry_id: str, body: RenameEntry, owner: Identity = Depends(identity)):
        return await service.rename(owner, entry_id, body)

    @router.delete("/entries/{entry_id}")
    async def delete(
        entry_id: str,
        version: str = Query(min_length=1, max_length=128),
        owner: Identity = Depends(identity),
    ):
        return await service.delete(owner, entry_id, version)

    @router.post("/uploads", status_code=201)
    async def create_upload(body: UploadCreate, owner: Identity = Depends(identity)):
        return await service.create_upload(owner, body)

    @router.get("/uploads/{upload_id}")
    async def query_upload(upload_id: str, owner: Identity = Depends(identity)):
        await service.context(owner)
        return service.upload_view(service.task("workspace_upload", owner, upload_id))

    @router.put("/uploads/{upload_id}/items/{item_id}/content")
    async def upload(
        upload_id: str, item_id: str, request: Request, owner: Identity = Depends(identity)
    ):
        return await service.upload(owner, upload_id, item_id, request)

    @router.post("/uploads/{upload_id}/items/{item_id}/retry")
    async def retry(upload_id: str, item_id: str, owner: Identity = Depends(identity)):
        return await service.retry_item(owner, upload_id, item_id)

    @router.get("/entries/{entry_id}/content")
    @router.head("/entries/{entry_id}/content", include_in_schema=False)
    async def content(
        entry_id: str,
        request: Request,
        disposition: str = Query("attachment", pattern="^(inline|attachment)$"),
        owner: Identity = Depends(identity),
    ):
        storage = await service.context(owner)
        rel = storage.decode(entry_id)
        stream, info = await service.io(storage.open_file, rel)
        name = rel.rsplit("/", 1)[-1]
        media = content_type(name)
        if disposition == "inline":
            if media.startswith("text/"):
                media = "text/plain"
            elif media not in {
                "application/pdf",
                "image/png",
                "image/jpeg",
                "image/gif",
                "image/webp",
                "image/bmp",
            }:
                disposition = "attachment"
        return await file_response(
            service, stream, info.st_size, name, media, version(info), request, disposition
        )

    @router.post("/archives", status_code=202)
    async def create_archive(body: ArchiveCreate, owner: Identity = Depends(identity)):
        return await jobs.create(owner, body)

    @router.get("/archives/{archive_id}")
    async def query_archive(archive_id: str, owner: Identity = Depends(identity)):
        await service.context(owner)
        return jobs.view(service.task("workspace_archive", owner, archive_id))

    @router.get("/archives/{archive_id}/content")
    @router.head("/archives/{archive_id}/content", include_in_schema=False)
    async def archive_content(
        archive_id: str, request: Request, owner: Identity = Depends(identity)
    ):
        await service.context(owner)
        row = service.task("workspace_archive", owner, archive_id)
        if row["status"] != "succeeded":
            raise WorkspaceError(
                "ARCHIVE_NOT_READY", "ZIP is not ready for download", 409, retryable=True
            )
        stream = await service.io(lambda: open(row["_path"], "rb"))
        return await file_response(
            service,
            stream,
            row["size_bytes"],
            row["filename"],
            "application/zip",
            row["sha256"],
            request,
            "attachment",
        )

    app.include_router(router)


async def file_response(service, stream, size, name, media, etag, request, disposition):
    headers = {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}",
        "Content-Length": str(size),
        "Accept-Ranges": "bytes",
        "ETag": f'"{etag}"',
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-cache",
    }
    start, end, status = 0, size - 1, 200
    value = request.headers.get("range", "")
    if request.headers.get("if-range", headers["ETag"]) != headers["ETag"]:
        value = ""
    if request.headers.get("if-none-match") == headers["ETag"]:
        await service.io(stream.close)
        return Response(status_code=304, headers={"ETag": headers["ETag"]})
    if value and request.method != "HEAD":
        try:
            unit, span = value.split("=", 1)
            lower, upper = span.split("-", 1)
            if unit != "bytes" or "," in span or size == 0:
                raise ValueError()
            if lower:
                start = int(lower)
                end = min(int(upper), size - 1) if upper else size - 1
            else:
                suffix = int(upper)
                if suffix <= 0:
                    raise ValueError()
                start = max(0, size - suffix)
            if start < 0 or start >= size or end < start:
                raise ValueError()
        except ValueError:
            await service.io(stream.close)
            return JSONResponse(
                {
                    "error": WorkspaceError(
                        "INVALID_RANGE", "requested range is not satisfiable", 416
                    ).body
                },
                status_code=416,
                headers={"Content-Range": f"bytes */{size}"},
            )
        status = 206
        headers.update(
            {"Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(end - start + 1)}
        )
    if request.method == "HEAD":
        await service.io(stream.close)
        return Response(headers=headers, media_type=media)

    async def chunks():
        try:
            await service.io(stream.seek, start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = await service.io(stream.read, min(256 * 1024, remaining))
                if not chunk:
                    raise OSError("source truncated during download")
                remaining -= len(chunk)
                yield chunk
        finally:
            await service.io(stream.close)

    return StreamingResponse(
        chunks(),
        status_code=status,
        headers=headers,
        media_type=media,
        background=BackgroundTask(stream.close),
    )
