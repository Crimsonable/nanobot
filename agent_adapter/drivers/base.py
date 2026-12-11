"""Code representation of the same public Agent protocol, not a second wire format."""
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Protocol

from agent_backend.models import Result, Submit
from agent_backend.protocol import AgentEvent, Resources, SessionArchive, SessionInfo, SessionSpec


@dataclass
class Observation:
    checkpoint: dict
    events: list[AgentEvent] = field(default_factory=list)
    result: Result | None = None
    # Published event containing the first nonempty root assistant text in this batch.
    first_text_event_id: str | None = None


class SessionChanges:
    """Wake an execution when its native session or a discovered descendant changes."""

    def __init__(self):
        self.listeners: dict[asyncio.Event, set[str]] = {}

    @contextmanager
    def listen(self, root):
        signal = asyncio.Event()
        self.listeners[signal] = {root}
        try:
            yield signal
        finally:
            del self.listeners[signal]

    def include_tree(self, root, tree):
        for sessions in self.listeners.values():
            if root in sessions:
                sessions.update(item["id"] for item in tree)

    def notify(self, session=None):
        for signal, sessions in self.listeners.items():
            if session is None or session in sessions:
                signal.set()


class AgentDriver(Protocol):
    capabilities: dict
    changes: SessionChanges

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def ready(self) -> bool: ...
    async def busy(self) -> bool: ...
    async def session(self, session_id: str) -> SessionInfo: ...
    async def ensure_session(self, session_id: str, spec: SessionSpec) -> SessionInfo: ...
    def prepare(self, submit: Submit) -> dict: ...
    async def submit(self, submit: Submit, checkpoint: dict) -> None: ...
    async def cancel(self, checkpoint: dict) -> None: ...
    async def observe(self, submit: Submit, checkpoint: dict) -> Observation: ...
    async def export_session(self, session_id: str) -> SessionArchive: ...
    async def import_session(self, archive: SessionArchive, workspace: str) -> None: ...
    async def verify_session(self, archive: SessionArchive, workspace: str, *, missing_ok=False) -> None: ...
    async def delete_session(self, archive: SessionArchive, workspace: str) -> None: ...
    async def configure(self, resources: Resources) -> None: ...
