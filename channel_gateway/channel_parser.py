"""Common channel contracts. Execution and delivery have separate contexts."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi.responses import Response

from agent_backend.ingress import Inbound
from agent_backend.models import Attachment, Identity, Result


@dataclass
class ParsedInbound:
    inbound: Inbound | None
    reply_target: dict[str, str] = field(default_factory=dict)
    acknowledgement: dict | None = None


@dataclass
class ChannelOutput:
    row: dict
    mode: Literal["json", "sse", "callback"]
    result: Result | None = None
    stream: Response | None = None

    def json(self) -> dict:
        identity = self.row["submit"]["identity"]
        return {"request_id": self.row["request_id"], "status": self.row["status"], **identity,
                "chat_id": self.row["chat_id"], "bucket_id": self.row["bucket_id"],
                "session_title": self.row.get("session_title"),
                "identity_id": Identity.model_validate(identity).identity_id,
                "metadata": self.row["metadata"],
                **(self.result.model_dump(mode="json") if self.result else {})}

    def message(self) -> dict:
        result = self.result
        if result is None:
            raise ValueError("final result is required for channel delivery")
        identity = self.row["submit"]["identity"]
        metadata = {**self.row["metadata"], "user_id": identity["user_id"],
                    "request_id": result.request_id}
        if result.usage:
            metadata["usage"] = result.usage.model_dump()
        return {"chat_id": self.row["chat_id"], "content": result.content,
                "attachments": [a.model_dump(mode="json") for a in result.attachments],
                "metadata": metadata}


class ChannelParser(ABC):
    provider: str
    supports_sse = False

    @abstractmethod
    async def parse_inbound(self, payload: dict[str, Any]) -> ParsedInbound: ...

    @abstractmethod
    async def parse_outbound(self, output: ChannelOutput) -> dict | Response | None:
        """Return JSON/a streaming response, or deliver the final callback."""

    @abstractmethod
    async def publish_attachment(self, *, row: dict, attachment: Attachment, data: bytes,
                                 storage=None) -> dict: ...
