from __future__ import annotations

import base64
import hashlib
import json
import secrets
import string
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from Crypto.Cipher import AES
from loguru import logger

from agent_backend.ingress import Inbound
from channel_gateway.attachments import qxt_media_id
from channel_gateway.channel_parser import ChannelOutput, ChannelParser, ParsedInbound
from channel_gateway.http_state import SEND_MSG_TIMEOUT, check_response_status, get_dispatch_session

_AES_BLOCK_SIZE = 16
_MESSAGE_EVENTS = {"p2p_chat_receive_msg", "group_chat_at_bot"}


class QxtIMParser(ChannelParser):
    provider = "qxt"

    def __init__(self, *, frontend_id: str, frontend_config: dict[str, Any]) -> None:
        self.frontend_id = frontend_id
        self.appid = str(frontend_config.get("app_id", "")).strip()
        self.appsecret = str(frontend_config.get("app_secret", "")).strip()
        self.corpid = str(frontend_config.get("corp_id", "")).strip()
        # Match the k8s channel contract: callback_token is optional and defaults to empty.
        self.token = str(frontend_config.get("callback_token") or "").strip()
        self.access_url = str(frontend_config.get("access_url", "")).strip()
        self.send_msg_url = str(frontend_config.get("send_msg_url", "")).strip()

    def start(self) -> None:
        for name in (
            "appid",
            "appsecret",
            "corpid",
            "access_url",
            "send_msg_url",
        ):
            if not getattr(self, name):
                raise ValueError(f"QXT configuration requires {name}")

    def stop(self) -> None:
        pass

    def supports_subscribe(self) -> bool:
        return True

    async def parse_inbound(self, payload):
        from types import SimpleNamespace
        acknowledgement, message = self.process_subscribe_form(SimpleNamespace(**payload))
        if message is None:
            return ParsedInbound(None, acknowledgement=acknowledgement)
        event = message["event"]
        inbound = Inbound.model_validate(event)
        return ParsedInbound(inbound, inbound.metadata["reply_target"], acknowledgement)

    async def parse_outbound(self, output: ChannelOutput):
        if output.mode != "callback":
            raise ValueError("QXT supports final callback delivery only")
        payload = output.message()
        # New attachments were already delivered by publish_attachment. Historical
        # media receipts remain readable, but are never sent a second time here.
        payload["attachments"] = []
        if str(payload["content"]).strip():
            return await self.post_message(payload=payload)

    async def publish_attachment(self, *, row, attachment, data, storage=None):
        target = row["gateway_context"]["reply_target"]
        recipient = self.recipient(target)
        receipt = await self.upload_outbound_attachment(data=data, filename=attachment.filename,
            content_type=attachment.content_type, sha256=attachment.sha256)
        token = await self.get_access_token()
        await self._send_message(send_meta=recipient, access_token=token,
            message_type="file", message={"media_id": receipt["media_id"]})
        return {"delivered": True}

    @staticmethod
    def recipient(target):
        if target.get("type") != "qxt":
            raise ValueError("qxt reply_target is required")
        recipient = {key: target[key] for key in ("to_group_id", "to_single_uid") if target.get(key)}
        if len(recipient) != 1:
            raise ValueError("qxt requires exactly one recipient")
        return recipient

    @staticmethod
    def _sha1(text: str) -> str:
        return hashlib.sha1(text.encode()).hexdigest()

    @staticmethod
    def _md5(text: str) -> str:
        return hashlib.md5(text.encode()).hexdigest()

    @staticmethod
    def _pkcs7_pad(text: str, block_size: int = _AES_BLOCK_SIZE) -> bytes:
        data = text.encode("utf-8")
        pad_len = block_size - (len(data) % block_size)
        return data + bytes([pad_len] * pad_len)

    @staticmethod
    def _pkcs7_unpad(data: bytes, block_size: int = _AES_BLOCK_SIZE) -> bytes:
        if not data:
            raise ValueError("empty decrypted payload")
        pad_len = data[-1]
        if pad_len < 1 or pad_len > block_size:
            raise ValueError(f"invalid padding length: {pad_len}")
        if data[-pad_len:] != bytes([pad_len] * pad_len):
            raise ValueError("invalid PKCS#7 padding")
        return data[:-pad_len]

    def _aes_decrypt(self, appsecret: str, text: str) -> str | None:
        try:
            iv = self._md5(appsecret)[:16].encode("utf-8")
            cipher = AES.new(appsecret.encode("utf-8"), AES.MODE_CBC, iv)
            decrypted_bytes = cipher.decrypt(base64.b64decode(text))
            return self._pkcs7_unpad(decrypted_bytes).decode("utf-8")
        except Exception as exc:
            logger.error("qxt aes decrypt failed: {}", exc)
            return None

    def _msgSignature(
        self, signature: str, timeStamp: str, nonce: str, encrypt: str
    ) -> str:
        return self._sha1("".join(sorted([signature, timeStamp, nonce, encrypt])))

    @staticmethod
    def generate_random_string(length: int = 16) -> str:
        chars = string.ascii_letters + string.digits
        return "".join(secrets.choice(chars) for _ in range(length))

    def decrypt(
        self,
        signature: str,
        timeStamp: str,
        nonce: str,
        encrypt: str,
        token: str | None = None,
        appsecret: str | None = None,
    ) -> str | None:
        verification_token = self.token if token is None else token
        secret = self.appsecret if appsecret is None else appsecret
        if (
            self._msgSignature(verification_token, timeStamp, nonce, encrypt)
            != signature
        ):
            raise ValueError("Signature verification error")
        return self._aes_decrypt(secret, encrypt)

    def encrypt(
        self,
        timeStamp: str | None = None,
        nonce: str | None = None,
        text: str = "",
        token: str | None = None,
        appsecret: str | None = None,
    ) -> dict[str, str]:
        verification_token = self.token if token is None else token
        secret = self.appsecret if appsecret is None else appsecret
        timeStamp = timeStamp or str(int(time.time()))
        nonce = nonce or self.generate_random_string()

        iv = self._md5(secret)[:16].encode("utf-8")
        cipher = AES.new(secret.encode("utf-8"), AES.MODE_CBC, iv)
        encrypted_text = base64.b64encode(cipher.encrypt(self._pkcs7_pad(text))).decode(
            "utf-8"
        )
        signature = self._msgSignature(
            verification_token, timeStamp, nonce, encrypted_text
        )
        return {
            "msgSignature": signature,
            "timeStamp": timeStamp,
            "nonce": nonce,
            "encrypt": encrypted_text,
        }

    async def get_access_token(self) -> str:
        access_url = self.access_url
        if not access_url:
            raise RuntimeError("access_url is not configured")
        if not self.corpid:
            raise RuntimeError("corp_id is not configured")
        if not self.appid:
            raise RuntimeError("app_id is not configured")

        async with get_dispatch_session().get(
            access_url,
            params={"corpid": self.corpid, "appid": self.appid},
        ) as response:
            response_text = await response.text()
            check_response_status("access_token", response.status, response_text)
            payload = json.loads(response_text or "{}")
            access_token = payload.get("access_token")
            if not access_token:
                raise RuntimeError(
                    f"access_token missing in response: {response_text} with corpid:{self.corpid};appid:{self.appid};"
                )
            return str(access_token)

    def process_subscribe_form(
        self, sub_form: Any
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        decrypted = self.decrypt(
            signature=sub_form.msgSignature,
            timeStamp=sub_form.timeStamp,
            nonce=sub_form.nonce,
            encrypt=sub_form.encrypt,
        )
        if not decrypted:
            raise ValueError("empty decrypted payload")
        try:
            payload = dict(json.loads(decrypted))
        except json.JSONDecodeError as exc:
            raise ValueError("invalid payload") from exc
        event_type = str(payload.get("event_type") or "")
        logger.debug(
            "qxt subscribe payload parsed frontend_id={} event_type={} payload_size={}",
            self.frontend_id,
            event_type or "(empty)",
            len(decrypted),
        )
        if event_type == "check_url":
            logger.info(
                "received qxt URL verification request frontend_id={}", self.frontend_id
            )
            return self.encrypt(text="success"), None
        if event_type not in _MESSAGE_EVENTS:
            logger.info("ignore qxt subscribe event_type={}", event_type)
            return self.encrypt(text="success"), None

        return self.encrypt(text="success"), self.normalize_subscribe_payload(payload)

    def normalize_subscribe_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        event_type = str(payload.get("event_type") or "")
        if event_type not in _MESSAGE_EVENTS:
            return payload

        event = dict(payload.get("event") or {})
        message = dict(event.get("message") or {})
        sender_uid = str(event.get("sender_uid") or "")
        sender_account = str(event.get("sender_account") or "")
        chat_id = str(message.get("chat_id") or "")
        content = str(message.get("content") or "")
        recipient = (
            {"to_group_id": chat_id}
            if event_type == "group_chat_at_bot"
            else {"to_single_uid": sender_uid}
        )
        metadata = {
            "provider": "qxt",
            "frontend_id": self.frontend_id,
            "event_type": event_type,
            "chat_type": str(message.get("chat_type", "")),
            "message_type": str(message.get("type", "")),
            "message_id": str(message.get("message_id", "")),
            "timestamp": str(payload.get("timestamp", "")),
            "source": "subscribe",
            "reply_target": {"type": "qxt", "frontend_id": self.frontend_id, **recipient},
        }
        return {
            "event_type": "im_message_receive",
            "event": {"chat_id": chat_id, "user_id": sender_account, "content": content,
                      "attachments": [], "metadata": metadata},
        }

    async def _send_message(
        self,
        *,
        send_meta: dict[str, Any],
        access_token: str,
        message_type: str,
        message: dict[str, Any],
    ) -> dict[str, Any]:
        async with get_dispatch_session().post(self.send_msg_url, params={"access_token": access_token},
                json={**send_meta, "type": message_type, "message": message}) as response:
            body = await response.text()
            logger.info("send_message response status={} body_len={}", response.status, len(body))
            check_response_status("send_message", response.status, body)
            return {"status": response.status, "body": body}

    async def post_message(self, *, payload: dict[str, object]) -> dict[str, object]:
        recipient = self.recipient(payload["metadata"]["reply_target"])
        try:
            media_ids = [qxt_media_id(a, self.frontend_id) for a in payload.get("attachments") or []]
        except ValueError as exc:
            raise ValueError("QXT requires media uploaded for this frontend") from exc
        if not self.send_msg_url:
            raise RuntimeError("send_msg_url is not configured")
        token = await self.get_access_token()
        result = {"message": None, "attachments": []}
        if str(payload.get("content") or "").strip():
            result["message"] = await self._send_message(send_meta=recipient, access_token=token,
                message_type="text", message={"content": payload["content"]})
        for media_id in media_ids:
            response = await self._send_message(send_meta=recipient, access_token=token,
                message_type="file", message={"media_id": media_id})
            result["attachments"].append({"media_id": media_id, "response": response})
        return result

    async def upload_outbound_attachment(self, *, data: bytes, filename: str, content_type: str,
                                         sha256: str | None = None) -> dict:
        parsed = urlparse(self.send_msg_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise RuntimeError("send_msg_url is not configured")
        token = await self.get_access_token()
        upload_type = ("audio" if content_type.startswith("audio/") else "image"
                       if Path(filename).suffix.lower() in {".jpg", ".jpeg", ".png"}
                       or content_type in {"image/jpeg", "image/png"} else "file")
        form = aiohttp.FormData()
        form.add_field("type", upload_type)
        form.add_field("media", data, filename=filename, content_type=content_type)
        upload_url = f"{parsed.scheme}://{parsed.netloc}/v2/media/upload"
        log_url = f"{parsed.scheme}://{parsed.netloc.rsplit('@', 1)[-1]}/v2/media/upload"
        context = (f"frontend_id={self.frontend_id} filename={filename!r} file_bytes={len(data)} "
                   f"content_type={content_type!r} upload_type={upload_type} "
                   f"sha256={sha256 or hashlib.sha256(data).hexdigest()} endpoint={log_url}")

        def response_summary(text: str) -> str:
            for secret in (token, self.appsecret, self.token):
                if secret:
                    text = text.replace(secret, "[REDACTED]")
            return " ".join(text.split())[:1000]

        started = time.monotonic()
        logger.info("attachment_upload stage=qxt event=start {} timeout_seconds={}", context, SEND_MSG_TIMEOUT)
        try:
            async with get_dispatch_session().post(upload_url,
                    params={"access_token": token}, data=form) as response:
                if response.status >= 400:
                    logger.warning("attachment_upload stage=qxt event=rejected {} http_status={} elapsed_ms={} response={!r}",
                                   context, response.status, int((time.monotonic() - started) * 1000),
                                   response_summary(await response.text()))
                    raise RuntimeError(f"QXT media upload failed with {response.status}")
                try:
                    payload = await response.json(content_type=None)
                except (ValueError, UnicodeError):
                    logger.warning("attachment_upload stage=qxt event=invalid_response {} http_status={} response={!r}",
                                   context, response.status, response_summary(await response.text()))
                    raise
                media_id = (payload.get("media_id") or payload.get("mediaId")) if isinstance(payload, dict) else None
                if not isinstance(media_id, str) or not media_id.strip():
                    logger.warning("attachment_upload stage=qxt event=missing_media_id {} http_status={} response={!r}",
                                   context, response.status, response_summary(await response.text()))
                    raise RuntimeError("QXT media upload response is missing media_id")
        except (aiohttp.ClientError, TimeoutError) as exc:
            logger.warning("attachment_upload stage=qxt event=transport_error {} error_type={} elapsed_ms={} timeout_seconds={}",
                           context, type(exc).__name__, int((time.monotonic() - started) * 1000), SEND_MSG_TIMEOUT)
            raise
        logger.info("attachment_upload stage=qxt event=completed {} http_status={} elapsed_ms={}",
                    context, response.status, int((time.monotonic() - started) * 1000))
        return {"storage": "qxt", "frontend_id": self.frontend_id,
                "media_id": media_id, "upload_type": upload_type}
