from __future__ import annotations

import asyncio
import io
import json
from typing import Any
from urllib.parse import quote

from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from agent_backend.ingress import Inbound
from agent_backend.models import Identity, digest
from channel_gateway.channel_parser import ChannelOutput, ChannelParser, ParsedInbound
from channel_gateway.http_state import check_response_status, get_dispatch_session


class WebIMParser(ChannelParser):
    provider = "web"
    supports_sse = True

    def __init__(self, *, frontend_id: str, frontend_config: dict[str, Any]) -> None:
        self.frontend_id = frontend_id
        self.send_msg_url = str(frontend_config.get("send_msg_url", "")).strip()

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def supports_subscribe(self) -> bool:
        return False

    async def parse_inbound(self, payload):
        try:
            inbound = Inbound.model_validate(payload)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from None
        # Delivery context is generated from the route, never from client JSON.
        return ParsedInbound(inbound.model_copy(update={"gateway_context": None}))

    async def parse_outbound(self, output: ChannelOutput):
        if output.mode == "sse":
            if output.stream is None:
                raise ValueError("SSE source is required")
            return output.stream
        if output.mode == "json":
            return output.json()
        payload = output.message()
        payload["metadata"]["session_title"] = output.row.get("session_title")
        return await self.post_message(payload=payload)

    @staticmethod
    def storage_client(storage):
        import boto3
        from botocore.config import Config
        return boto3.client("s3", endpoint_url=storage.endpoint,
            aws_access_key_id=storage.credential("access_key"),
            aws_secret_access_key=storage.credential("secret_key"),
            region_name=storage.region, config=Config(signature_version="s3v4"))

    async def publish_attachment(self, *, row, attachment, data, storage=None):
        if storage is None:
            raise RuntimeError("attachment_storage is not configured for this Web frontend")
        identity = Identity.model_validate(row["submit"]["identity"])
        key = digest([identity.frontend_id, row["request_id"], attachment.attachment_id])
        object_key = "/".join([storage.key_prefix.strip("/"), identity.identity_id, key,
                               attachment.sha256, attachment.filename])

        def upload():
            client = self.storage_client(storage)
            client.upload_fileobj(io.BytesIO(data), storage.bucket, object_key,
                                 ExtraArgs={"ContentType": attachment.content_type})
            url = (storage.public_base_url.rstrip("/") + "/" + quote(object_key)
                   if storage.public_base_url else client.generate_presigned_url("get_object",
                       Params={"Bucket": storage.bucket, "Key": object_key},
                       ExpiresIn=storage.presign_expiry_seconds))
            return {"url": url, "storage": "minio", "object_key": object_key}

        return await asyncio.to_thread(upload)


    async def post_message(
        self, *, payload: dict[str, object]
    ) -> dict[str, object]:
        if not self.send_msg_url:
            raise RuntimeError("web send_msg_url is not configured")

        metadata = dict(payload.get("metadata") or {})
        user_id = str(metadata.get("user_id") or "").strip()
        attachments = list(payload.get("attachments") or [])
        outbound_payload = {
            "frontend_id": self.frontend_id,
            "user_id": user_id,
            "chat_id": str(payload.get("chat_id") or ""),
            "content": str(payload.get("content") or ""),
            "attachments": attachments,
            "metadata": metadata,
        }

        async with get_dispatch_session().post(
            self.send_msg_url,
            json=outbound_payload,
        ) as response:
            response_text = await response.text()
            check_response_status("web outbound", response.status, response_text)
            content_type = str(response.headers.get("Content-Type") or "")
            if "application/json" in content_type:
                return (
                    json.loads(response_text)
                    if response_text.strip()
                    else {"status": "accepted"}
                )
            return {"status": "accepted", "response_text": response_text}
