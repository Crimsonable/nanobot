import asyncio
import hashlib
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from test_gateway import system as system

from agent_backend.config import FrontendSettings
from agent_backend.models import Attachment, Result
from channel_gateway.channel_parser import ChannelParser


def qxt_parser(gateway):
    gateway.config.frontends["web"].channels = {"web": {}, "qxt": {
        "app_id":"a","app_secret":"0123456789abcdef","corp_id":"c",
        "access_url":"https://qxt.test/token","send_msg_url":"https://qxt.test/send"}}
    return gateway.channels.parser("web", "qxt")


def envelope(parser, *, event_type="p2p_chat_receive_msg"):
    return parser.encrypt(text=json.dumps({"event_type":event_type,"event":{
        "sender_uid":"uid","sender_account":"alice","message":{"chat_id":"chat","content":"hello"}}}))


async def test_qxt_and_web_share_frontend_but_routes_choose_channel(system):
    app, cu, native = system
    gw = app.state.service
    parser = qxt_parser(gw)
    assert isinstance(parser, ChannelParser)
    parser.post_message = AsyncMock()
    del gw.channels.__dict__["deliver"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://gw") as http:
        check = await http.post("/subscribe/web",json=envelope(parser,event_type="check_url"))
        assert check.status_code == 200 and not cu.db.records("request")
        response = await http.post("/subscribe/web",json=envelope(parser))
        assert response.status_code == 200
        row = cu.db.records("request")[0]
        assert row["submit"]["identity"]["frontend_id"] == "web"
        assert row["gateway_context"]["channel"] == "qxt"
        assert row["gateway_context"]["reply_target"]["to_single_uid"] == "uid"
        assert not {"provider","reply_target","frontend_id"} & row["submit"].get("metadata",{}).keys()
        assert "gateway_context" not in row["submit"] and "stream" not in row["submit"]
        parser.post_message.assert_not_awaited()
        native.answer(row)
        await asyncio.wait_for(asyncio.gather(*gw.tasks),5)
        parser.post_message.assert_awaited_once()
        assert parser.post_message.call_args.kwargs["payload"]["content"] == "done"
        assert (await http.get(f"/requests/web/{row['request_id']}")).status_code == 200
        assert parser.post_message.await_count == 1
        gw.backend.wait_result = AsyncMock(return_value=Result(request_id="web2",status="completed",content="web reply"))
        response = await http.post("/inbound-sync/web",json={"user_id":"alice","chat_id":"chat",
            "request_id":"web2","content":"hello","gateway_context":{"channel":"qxt","mode":"callback"},
            "metadata":{"provider":"qxt","reply_target":{"to_single_uid":"forged"}}})
        assert response.status_code == 200
        web = cu.db.get("request","web2")
        assert web["gateway_context"]["channel"] == "web" and not web["gateway_context"]["reply_target"]
        assert web["submit"]["session_id"] == row["submit"]["session_id"]
        assert parser.post_message.await_count == 1


@pytest.mark.parametrize("failed", [False, True])
async def test_qxt_upload_sends_immediately_without_persisting_media(system, failed):
    app, cu, native = system
    gw = app.state.service
    parser = qxt_parser(gw)
    calls = []
    async def upload(**kwargs):
        calls.append("upload")
        return {"media_id":"private-media"}
    async def send(**kwargs):
        calls.append("send")
        assert kwargs["send_meta"] == {"to_single_uid":"uid"}
        assert kwargs["message"] == {"media_id":"private-media"}
        if failed: raise RuntimeError("channel unavailable")
        return {"status":200}
    parser.upload_outbound_attachment = upload
    parser.get_access_token = AsyncMock(return_value="mock")
    parser._send_message = send
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://gw") as http:
        assert (await http.post("/subscribe/web",json=envelope(parser))).status_code == 200
        row = cu.db.records("request")[0]
        rid = row["request_id"]
        headers = {"x-bucket-id":"b","x-adapter-token":"test","x-root-session-id":row["submit"]["session_id"]}
        response = await http.post(f"/internal/attachments/web/{rid}/a",headers=headers,
            params={"filename":"report.txt","sha256":hashlib.sha256(b"report").hexdigest()},content=b"report")
        assert response.status_code == (502 if failed else 200)
        assert calls == ["upload","send"]
        assert "private-media" not in response.text
        assert not gw.db.records("artifact") and not gw.db.records("published")
        if not failed:
            receipt = response.json()
            assert receipt["delivered"] is True and not receipt["url"] and "media_id" not in receipt
            parser.post_message = AsyncMock()
            adapter = await gw.backend.client("b")
            await adapter.service.register_artifact(rid, row["submit"]["session_id"], Attachment.model_validate(receipt))
            adapter.service.finish(adapter.service.record(rid), Result(request_id=rid,status="completed",content="done"))
            result = await gw.backend.poll(gw.context(row))
            assert result.attachments[0].delivered
            await gw.channels.output(gw.context(row),result,mode="callback")
            assert parser.post_message.call_args.kwargs["payload"]["attachments"] == []
            assert calls == ["upload","send"]


def test_multichannel_configuration_has_no_runtime_provider_requirement():
    f = FrontendSettings(frontend_id="business",bucket={},channels={"web":{},"qxt":{"app_id":"a"}})
    assert set(f.channels) == {"web","qxt"}
    with pytest.raises(ValueError,match="unsupported channel"):
        FrontendSettings(frontend_id="business",bucket={},channels={"web":{"app_secret":"invalid"}})


async def test_web_callback_preserves_final_attachment_list(system):
    from test_gateway import accept
    app, _, _ = system
    gw = app.state.service
    row = await accept(system)
    adapter = await gw.backend.client("b")
    attachment = Attachment(attachment_id="a", filename="report.txt", url="https://files.test/report.txt")
    await adapter.service.register_artifact("r", row["submit"]["session_id"], attachment)
    adapter.service.finish(adapter.service.record("r"), Result(request_id="r", status="completed", content="done"))
    result = await gw.backend.poll(row)
    parser = gw.channels.parser("web", "web")
    parser.post_message = AsyncMock()
    await gw.channels.output(row, result, mode="callback")
    assert parser.post_message.call_args.kwargs["payload"]["attachments"] == [attachment.model_dump(mode="json")]
    assert (await gw.query("web", "r"))["attachments"] == [attachment.model_dump(mode="json")]
    assert not gw.db.records("artifact") and not gw.db.records("published")
