import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from test_gateway import accept
from test_gateway import system as system

from agent_backend.config import StorageConfig
from agent_backend.models import Attachment
from agent_backend.protocol import RequestSnapshot
from channel_gateway.web_im_tool import WebIMParser


@pytest.mark.parametrize("public", [True, False])
async def test_web_attachment_upload_is_forwarded_without_gateway_storage(system, monkeypatch, public):
    app, cu, _ = system
    gw = app.state.service
    gw.config.frontends["web"].attachment_storage = StorageConfig(endpoint="http://minio",bucket="files",
        access_key="test",secret_key="test",public_base_url="https://files.test" if public else "")
    uploaded = []
    presign = Mock(return_value="https://files.test/signed")
    monkeypatch.setattr(WebIMParser, "storage_client", staticmethod(lambda _: SimpleNamespace(
        upload_fileobj=lambda stream,*a,**k: uploaded.append(stream.read()), generate_presigned_url=presign)))
    row = await accept(system)
    headers = {"x-bucket-id":"b","x-adapter-token":"test","x-root-session-id":row["submit"]["session_id"]}
    params = {"filename":"report.txt","sha256":hashlib.sha256(b"report").hexdigest()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://gw") as client:
        for _ in range(2):
            response = await client.post("/internal/attachments/web/r/a",headers=headers,params=params,content=b"report")
            assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["url"] == ("https://files.test/" + receipt["object_key"] if public else presign.return_value)
        assert uploaded == [b"report",b"report"]
        assert not gw.db.records("artifact") and not gw.db.records("published")
        for bad in [{**headers,"x-bucket-id":"other"},{**headers,"x-root-session-id":"other"}]:
            assert (await client.post("/internal/attachments/web/r/a",headers=bad,params=params,content=b"report")).status_code == 403
        assert (await client.post("/internal/attachments/web/r/a",headers=headers,
            params={**params,"sha256":"wrong"},content=b"report")).status_code == 400
        await cu.cancel("r")
        assert (await client.post("/internal/attachments/web/r/a",headers=headers,params=params,content=b"report")).status_code == 409


async def test_gateway_stream_limit_rejects_only_the_oversized_body(system):
    app, cu, _ = system
    gw = app.state.service
    await accept(system)
    gw.config.limits.file_bytes = 4
    receipt = Attachment(attachment_id="a", url="https://files.test/a").model_dump(mode="json")
    gw.artifacts.upload = AsyncMock(return_value=receipt)
    headers = {"x-bucket-id": "b", "x-adapter-token": "test",
               "x-root-session-id": cu.db.get("request", "r")["submit"]["session_id"]}

    async def chunks(tail):
        yield b"ab"
        yield tail

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client:
        url = "/internal/attachments/web/r/a"
        params = {"filename": "report.txt", "sha256": hashlib.sha256(b"abcd").hexdigest()}
        over = await client.post(url, headers=headers, params=params, content=chunks(b"cde"))
        assert over.status_code == 413 and over.json()["detail"] == "attachment exceeds limit"
        gw.artifacts.upload.assert_not_awaited()
        exact = await client.post(url, headers=headers, params=params, content=chunks(b"cd"))
        assert exact.status_code == 200 and gw.artifacts.upload.await_args.args[2] == b"abcd"



@pytest.mark.parametrize("reference", [{"url":"https://files.test/a"},{"delivered":True}])
async def test_result_receipts_are_read_only_from_adapter(system, reference):
    app, _, _ = system
    gw = app.state.service
    row = await accept(system)
    attachment = Attachment(attachment_id="a", **reference)
    client = await gw.backend.client("b")
    client.snapshot = AsyncMock(return_value=RequestSnapshot(request_id="r",session_id=row["submit"]["session_id"],
        status="completed",result={"request_id":"r","status":"completed","attachments":[attachment]}))
    result = await gw.backend.poll(row)
    assert result.attachments == [attachment]
    assert not gw.db.records("artifact") and not gw.db.records("published")
