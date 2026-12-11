from __future__ import annotations

import json
from unittest.mock import AsyncMock
from typing import Any

import pytest

from channel_gateway import qxt_im_tool as im_tools
from channel_gateway import qxt_im_tool


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        text: str = "{}",
        json_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._text = text
        self._json = json_data or {}
        self.headers = headers or {}

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def text(self) -> str:
        return self._text

    async def json(self, content_type: str | None = None) -> dict[str, Any]:
        return self._json

    async def read(self) -> bytes:
        return self._text.encode("utf-8")


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self.responses.pop(0)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self.responses.pop(0)


@pytest.mark.asyncio
async def test_qxt_post_message_accepts_unified_payload_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeSession([FakeResponse(status=200, text='{"ok":true}')])
    parser = im_tools.QxtIMParser(frontend_id="qxt", frontend_config={})
    parser.send_msg_url = "https://im.example.com/v2/message/bot_send_to_conversation"

    monkeypatch.setattr(qxt_im_tool, "get_dispatch_session", lambda: session)
    monkeypatch.setattr(parser, "get_access_token", AsyncMock(return_value="token-3"))

    result = await parser.post_message(
        payload={
            "chat_id": "ignored",
            "content": "done",
            "metadata": {
                "reply_target": {
                    "type": "qxt",
                    "to_single_uid": "user-3",
                }
            },
        }
    )

    assert result["message"] == {"status": 200, "body": '{"ok":true}'}
    assert session.calls[0]["json"] == {
        "to_single_uid": "user-3",
        "type": "text",
        "message": {"content": "done"},
    }


@pytest.mark.parametrize(
    "token_config",
    [{}, {"callback_token": ""}, {"callback_token": None}, {"callback_token": "token-1"}],
)
def test_qxt_callback_token_is_optional(token_config: dict[str, Any]) -> None:
    parser = im_tools.QxtIMParser(
        frontend_id="qxt",
        frontend_config={
            "app_id": "app-1",
            "app_secret": "0123456789abcdef",
            "corp_id": "corp-1",
            "access_url": "https://im.example.com/access_token",
            "send_msg_url": "https://im.example.com/send",
            **token_config,
        },
    )
    parser.start()
    token = token_config.get("callback_token") or ""
    encrypted = parser.encrypt(text=json.dumps({"event_type": "check_url"}), token=token)
    response, payload = parser.process_subscribe_form(type("SubForm", (), encrypted)())
    assert payload is None
    assert parser.decrypt(
        signature=response["msgSignature"], timeStamp=response["timeStamp"],
        nonce=response["nonce"], encrypt=response["encrypt"], token=token,
    ) == "success"
    with pytest.raises(ValueError, match="Signature verification error"):
        parser.process_subscribe_form(
            type("SubForm", (), {**encrypted, "msgSignature": "invalid"})()
        )


@pytest.mark.parametrize("callback_token", ["", "token-1"])
@pytest.mark.parametrize(
    ("event_type", "chat_type", "recipient"),
    [
        ("p2p_chat_receive_msg", "single", {"to_single_uid": "user-1"}),
        ("group_chat_at_bot", "group", {"to_group_id": "chat-1"}),
    ],
)
def test_qxt_subscribe_payload_is_normalized_to_unified_im_event(
    event_type: str, chat_type: str, recipient: dict[str, str], callback_token: str,
) -> None:
    parser = im_tools.QxtIMParser(frontend_id="qxt", frontend_config={})
    parser.token = callback_token
    parser.appsecret = "0123456789abcdef"

    encrypted = parser.encrypt(
        text=json.dumps(
            {
                "event_type": event_type,
                "timestamp": "123456",
                "event": {
                    "sender_uid": "user-1",
                    "sender_account": "account-1",
                    "message": {
                        "chat_id": "chat-1",
                        "content": "hello",
                        "chat_type": chat_type,
                        "type": "text",
                        "message_id": "msg-1",
                    },
                },
            }
        ),
        token=parser.token,
        appsecret=parser.appsecret,
    )

    response, payload = parser.process_subscribe_form(
        type(
            "SubForm",
            (),
            encrypted,
        )()
    )

    assert payload == {
        "event_type": "im_message_receive",
        "event": {
            "chat_id": "chat-1",
            "user_id": "account-1",
            "content": "hello",
            "attachments": [],
            "metadata": {
                "provider": "qxt",
                "frontend_id": "qxt",
                "event_type": event_type,
                "chat_type": chat_type,
                "message_type": "text",
                "message_id": "msg-1",
                "timestamp": "123456",
                "source": "subscribe",
                "reply_target": {
                    "type": "qxt",
                    "frontend_id": "qxt",
                    **recipient,
                },
            },
        },
    }
    assert response["encrypt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient", [{"to_single_uid": "user-1"}, {"to_group_id": "group-1"}])
@pytest.mark.parametrize("content", ["", "report ready"])
async def test_qxt_sends_uploaded_media_without_reupload(monkeypatch, recipient, content):
    parser = im_tools.QxtIMParser(frontend_id="qxt", frontend_config={"send_msg_url": "https://qxt.example/send"})
    monkeypatch.setattr(parser, "get_access_token", AsyncMock(return_value="token"))
    session = FakeSession([FakeResponse(), FakeResponse()])
    monkeypatch.setattr(qxt_im_tool, "get_dispatch_session", lambda: session)
    await parser.post_message(payload={"content": content,
        "metadata": {"reply_target": {"type": "qxt", **recipient}},
        "attachments": [{"storage": "qxt", "frontend_id": "qxt", "media_id": "media-1"}]})
    assert len(session.calls) == (2 if content else 1)
    assert session.calls[-1]["json"] == {**recipient, "type": "file", "message": {"media_id": "media-1"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [{"frontend_id": "other"}, {"storage": "minio"}, {"media_id": "  "}])
async def test_qxt_validates_all_media_before_sending_text_or_files(monkeypatch, invalid):
    parser = im_tools.QxtIMParser(frontend_id="qxt", frontend_config={"send_msg_url": "https://qxt.example/send"})
    token = AsyncMock()
    monkeypatch.setattr(parser, "get_access_token", token)
    media = {"storage": "qxt", "frontend_id": "qxt", "media_id": "m"}
    with pytest.raises(ValueError, match="QXT requires media uploaded for this frontend"):
        await parser.post_message(payload={"content": "report", "attachments": [media, {**media, **invalid}],
                                          "metadata": {"reply_target": {"type": "qxt", "to_group_id": "g"}}})
    token.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{}, {"media_id": ""}, {"media_id": 123}])
async def test_qxt_upload_requires_a_valid_media_id(monkeypatch, reply):
    parser = im_tools.QxtIMParser(frontend_id="qxt", frontend_config={"send_msg_url": "https://qxt.example/send"})
    monkeypatch.setattr(parser, "get_access_token", AsyncMock(return_value="token"))
    session = FakeSession([FakeResponse(json_data=reply)])
    monkeypatch.setattr(qxt_im_tool, "get_dispatch_session", lambda: session)
    with pytest.raises(RuntimeError, match="missing media_id"):
        await parser.upload_outbound_attachment(data=b"pdf", filename="report.pdf", content_type="application/pdf")
    call = session.calls[0]
    assert call["url"] == "https://qxt.example/v2/media/upload"
    assert call["params"] == {"access_token": "token"}
    fields = call["data"]._fields
    assert fields[0][0]["name"] == "type" and fields[0][2] == "file"
    assert fields[1][0]["name"] == "media" and fields[1][0]["filename"] == "report.pdf"
    assert fields[1][2] == b"pdf"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,event", [(413, "rejected"), (200, "missing_media_id")])
async def test_qxt_upload_error_diagnostics_redact_credentials(monkeypatch, status, event):
    parser = im_tools.QxtIMParser(frontend_id="qxt", frontend_config={
        "send_msg_url": "https://qxt.example/send", "app_secret": "private-app-secret",
        "callback_token": "private-callback-token"})
    token = "private-access-token"
    monkeypatch.setattr(parser, "get_access_token", AsyncMock(return_value=token))
    body = json.dumps({"message": "file too large", "access_token": token,
        "app_secret": parser.appsecret, "callback_token": parser.token, "padding": "x" * 2000})
    session = FakeSession([FakeResponse(status=status, text=body, json_data=json.loads(body))])
    monkeypatch.setattr(qxt_im_tool, "get_dispatch_session", lambda: session)
    messages = []
    sink = qxt_im_tool.logger.add(lambda message: messages.append(message.record["message"]))
    try:
        with pytest.raises(RuntimeError):
            await parser.upload_outbound_attachment(data=b"pdf", filename="report.pdf", content_type="application/pdf")
    finally:
        qxt_im_tool.logger.remove(sink)
    logged = "\n".join(messages)
    assert f"event={event}" in logged and f"http_status={status}" in logged
    assert "file_bytes=3" in logged and "file too large" in logged
    for secret in (token, parser.appsecret, parser.token):
        assert secret not in logged
    assert "[REDACTED]" in logged
    assert len(messages[-1].split("response=", 1)[1]) <= 1002
    assert "event=completed" not in logged


@pytest.mark.asyncio
async def test_qxt_upload_timeout_is_logged_and_propagated(monkeypatch):
    class TimeoutResponse(FakeResponse):
        async def __aenter__(self):
            raise TimeoutError("upload timed out")

    parser = im_tools.QxtIMParser(frontend_id="qxt", frontend_config={"send_msg_url": "https://qxt.example/send"})
    monkeypatch.setattr(parser, "get_access_token", AsyncMock(return_value="access-token"))
    monkeypatch.setattr(qxt_im_tool, "get_dispatch_session", lambda: FakeSession([TimeoutResponse()]))
    messages = []
    sink = qxt_im_tool.logger.add(lambda message: messages.append(message.record["message"]))
    try:
        with pytest.raises(TimeoutError):
            await parser.upload_outbound_attachment(data=b"pdf", filename="report.pdf", content_type="application/pdf")
    finally:
        qxt_im_tool.logger.remove(sink)
    logged = "\n".join(messages)
    assert "event=transport_error" in logged and "error_type=TimeoutError" in logged
    assert "timeout_seconds=30" in logged and "event=completed" not in logged

@pytest.mark.asyncio
@pytest.mark.parametrize('send_status', [200, 503])
async def test_qxt_publication_uploads_then_sends_and_returns_only_ack(monkeypatch, send_status):
    import hashlib
    from agent_backend.models import Attachment
    parser = im_tools.QxtIMParser(frontend_id='web-business', frontend_config={
        'app_id':'app','corp_id':'corp','access_url':'https://qxt.example/token','send_msg_url':'https://qxt.example/send'})
    session = FakeSession([
        FakeResponse(text='{"access_token":"token-1"}'),
        FakeResponse(json_data={'media_id':'media-private'}),
        FakeResponse(text='{"access_token":"token-2"}'),
        FakeResponse(status=send_status,text='{}'),
    ])
    monkeypatch.setattr(qxt_im_tool,'get_dispatch_session',lambda:session)
    attachment = Attachment(attachment_id='a',filename='a.pdf',size=3,sha256=hashlib.sha256(b'pdf').hexdigest())
    task = parser.publish_attachment(row={'gateway_context':{'reply_target':{'type':'qxt','to_single_uid':'uid'}}},
        attachment=attachment,data=b'pdf')
    if send_status == 200:
        assert await task == {'delivered':True}
    else:
        with pytest.raises(RuntimeError,match='503'):
            await task
    assert [c['method'] for c in session.calls] == ['GET','POST','GET','POST']
    assert session.calls[1]['url'].endswith('/v2/media/upload')
    assert session.calls[3]['json'] == {'to_single_uid':'uid','type':'file','message':{'media_id':'media-private'}}
