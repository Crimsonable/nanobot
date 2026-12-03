"""Regenerate the versioned public JSON Schema artifacts without starting an Agent."""
import json
from pathlib import Path

from pydantic import TypeAdapter

from agent_backend.event_profile import event_schema
from agent_backend.protocol import (CancelRequest, EventFrame, ExecutionRequest, RequestSnapshot,
    Resources, RestoreSession, SessionArchive, SessionInfo, SessionSpec)


def main():
    root = Path(__file__).resolve().parents[1] / "docs/protocol"
    root.mkdir(exist_ok=True)
    schema = TypeAdapter(ExecutionRequest | RequestSnapshot | EventFrame | Resources | RestoreSession
        | SessionArchive | SessionInfo | SessionSpec | CancelRequest).json_schema()
    schema.update({"$schema": "https://json-schema.org/draft/2020-12/schema", "title": "Agent Adapter Protocol 1.0"})
    for name, value in [("agent-v1.schema.json", schema), ("opencode-v1-events.schema.json", event_schema())]:
        (root / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
