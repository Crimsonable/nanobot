"""Backend-independent Agent Adapter Protocol 1.0 models."""
from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import Field, model_validator

from agent_backend.models import ExecutionStatus, Result, StrictModel, Submit, digest
from agent_backend.request_model import RequestModel
from agent_backend.event_profile import EVENT_PROPERTIES

PROTOCOL_VERSION = "1.0"
EVENT_PROFILE = "opencode-v1"


class ProtocolError(Exception):
    def __init__(self, code: str, message: str, status: int = 409, *, retryable=False):
        super().__init__(message)
        self.code, self.status, self.retryable = code, status, retryable


class SessionSpec(StrictModel):
    owner: dict[str, str]
    workspace: str


class SessionInfo(SessionSpec):
    id: str
    title: str | None = None


class ExecutionRequest(StrictModel):
    submit: Submit
    model_override: RequestModel | None = Field(default=None, alias="model_config", repr=False)

    def fingerprint(self):
        return digest({"submit": self.submit.model_dump(mode="json"),
                       "model": self.model_override.wire() if self.model_override else None})


class AgentEvent(StrictModel):
    """The existing OpenCode-compatible wire object; SSE IDs are separate."""
    id: str
    type: str
    properties: dict[str, Any]

    @model_validator(mode="after")
    def profile(self):
        if self.type not in EVENT_PROPERTIES or not self.id:
            raise ValueError("unsupported protocol event")
        if any(name not in self.properties for name in EVENT_PROPERTIES[self.type]):
            raise ValueError("missing event properties")
        return self


class SessionTitle(StrictModel):
    session_title: str


class EventFrame(StrictModel):
    sequence: int = Field(ge=1)
    event: Literal["adapter.event", "adapter.session", "adapter.result"]
    data: AgentEvent | SessionTitle | Result

    @model_validator(mode="after")
    def payload_type(self):
        expected = {"adapter.event": AgentEvent, "adapter.session": SessionTitle, "adapter.result": Result}
        if not isinstance(self.data, expected[self.event]):
            raise ValueError("event name and payload do not match")
        return self


class RequestSnapshot(StrictModel):
    request_id: str
    session_id: str
    status: Literal["queued", "accepted", "running", "completed", "failed", "cancelled"]
    session_title: str | None = None
    result: Result | None = None
    last_sequence: int = 0

    @property
    def execution_status(self) -> ExecutionStatus | None:
        if self.result is None:
            return None
        return ExecutionStatus.model_validate(self.result, from_attributes=True)


class SessionArchive(StrictModel):
    format: str
    version: int = 1
    session_id: str
    owner: dict[str, str]
    digest: str
    payload: Any

    @model_validator(mode="after")
    def checksum(self):
        if digest(self.payload) != self.digest:
            raise ValueError("session archive checksum mismatch")
        return self


class RestoreSession(StrictModel):
    archive: SessionArchive
    workspace: str


class McpServer(StrictModel):
    transport: Literal["http", "sse", "stdio"] = "http"
    url: str | None = None
    command: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def endpoint(self):
        if self.transport == "stdio":
            if not self.command or not self.command[0] or self.url is not None:
                raise ValueError("stdio MCP requires a command and no URL")
        elif not self.url or urlparse(self.url).scheme not in {"http", "https"} or not urlparse(self.url).netloc or self.command:
            raise ValueError("remote MCP requires an http(s) URL and no command")
        return self


class Resources(StrictModel):
    version: Literal[1] = 1
    mcp_servers: dict[str, McpServer] = Field(default_factory=dict)
    skills: list[str] | None = None


class CancelRequest(StrictModel):
    expired: bool = False

    def outcome(self, request_id: str) -> ExecutionStatus:
        if self.expired:
            return ExecutionStatus(request_id=request_id, status="failed", error="REQUEST_TIMEOUT")
        return ExecutionStatus(request_id=request_id, status="cancelled")
