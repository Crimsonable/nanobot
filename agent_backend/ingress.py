from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import ConfigDict, Field, StrictBool, field_validator

from agent_backend.models import Attachment, StrictModel
from agent_backend.request_model import RequestModel


class GatewayContext(StrictModel):
    """Opaque delivery context persisted by CU, never forwarded to the Agent."""
    channel: Literal["web", "qxt"]
    mode: Literal["json", "sse", "callback"]
    reply_target: dict[str, str] = Field(default_factory=dict)


class Inbound(StrictModel):
    """Lenient inbound contract.

    Unknown fields are ignored and a missing or blank `chat_id` falls back to
    `"default"` so legacy callers that omit or pad the field keep working.
    """

    model_config = ConfigDict(extra="ignore", serialize_by_alias=True)
    user_id: str
    chat_id: str = "default"
    content: str = Field(max_length=200_000)
    attachments: list[str | dict[str, Any]] = Field(default_factory=list, max_length=32)
    metadata: dict[str, Any] = Field(default_factory=dict)
    gateway_context: GatewayContext | None = Field(default=None, exclude_if=lambda value: value is None)
    request_id: str | None = None
    project_path: str | None = Field(default=None, max_length=4096, exclude_if=lambda value: value is None)
    model_override: RequestModel | None = Field(default=None, alias="model_config", repr=False,
                                               exclude_if=lambda value: value is None)
    # Omit false on the internal wire to preserve pre-stream request fingerprints.
    stream: StrictBool = Field(default=False, exclude_if=lambda value: not value)

    def wire(self, **kwargs) -> dict:
        payload = self.model_dump(**kwargs)
        if self.model_override is not None:
            payload["model_config"] = self.model_override.wire()
        return payload

    @field_validator("chat_id", mode="before")
    @classmethod
    def default_chat_id(cls, value: Any) -> str:
        if value is None:
            return "default"
        text = str(value)
        return text if text.strip() else "default"

    def attachment_references(self) -> list[Attachment]:
        return [_attachment_reference(value) for value in self.attachments]


def _attachment_reference(value: str | dict) -> Attachment:
    raw = {"url": value} if isinstance(value, str) else value
    reference = str(raw.get("url") or raw.get("path") or "")
    if not reference:
        raise ValueError("attachment requires a URL or file path")
    parsed = urlparse(reference)
    is_url = bool(parsed.scheme) and reference[1:2] != ":"
    filename = raw.get("filename") or Path(parsed.path.replace("\\", "/")).name or "attachment.bin"
    return Attachment(url=reference if is_url else "", path="" if is_url else reference,
                      filename=filename, requires_auth=bool(raw.get("requires_auth", False)),
                      content_type=raw.get("content_type") or mimetypes.guess_type(filename)[0]
                      or "application/octet-stream")
