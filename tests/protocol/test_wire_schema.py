import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import TypeAdapter, ValidationError
from referencing import Registry, Resource

from agent_backend.event_profile import EVENT_PROPERTIES, event_schema
from agent_backend.models import digest
from agent_backend.protocol import (
    AgentEvent,
    CancelRequest,
    EventFrame,
    ExecutionRequest,
    McpServer,
    RequestSnapshot,
    Resources,
    RestoreSession,
    SessionArchive,
    SessionInfo,
    SessionSpec,
)

ROOT = Path(__file__).resolve().parents[2] / "docs/protocol"
pytestmark = pytest.mark.protocol


def test_published_schemas_are_current_and_valid():
    schema = TypeAdapter(
        ExecutionRequest
        | RequestSnapshot
        | EventFrame
        | Resources
        | RestoreSession
        | SessionArchive
        | SessionInfo
        | SessionSpec
        | CancelRequest
    ).json_schema()
    schema.update(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "Agent Adapter Protocol 1.0",
        }
    )
    assert json.loads((ROOT / "agent-v1.schema.json").read_text(encoding="utf-8")) == schema
    assert (
        json.loads((ROOT / "opencode-v1-events.schema.json").read_text(encoding="utf-8"))
        == event_schema()
    )
    for path in ROOT.glob("*.schema.json"):
        Draft202012Validator.check_schema(json.loads(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize("kind,fields", list(EVENT_PROPERTIES.items()))
def test_event_profile_rejects_missing_required_properties(kind, fields):
    for missing in fields:
        with pytest.raises(ValidationError, match="missing event properties"):
            AgentEvent(id="e", type=kind, properties={f: {} for f in fields if f != missing})


@pytest.mark.parametrize(
    "value",
    [
        {"id": "e", "type": "engine.private.event", "properties": {}},
        {"id": "", "type": "session.idle", "properties": {"sessionID": "s"}},
        {"id": "e", "type": "session.idle", "properties": {"sessionID": "s"}, "native": {}},
    ],
)
def test_unknown_event_types_empty_ids_and_private_envelopes_are_rejected(value):
    with pytest.raises(ValidationError):
        AgentEvent.model_validate(value)


@pytest.mark.parametrize(
    "name,payload",
    [
        ("adapter.event", {"session_title": "Title"}),
        ("adapter.result", {"id": "e", "type": "session.idle", "properties": {"sessionID": "s"}}),
        ("adapter.session", {"request_id": "r", "status": "completed"}),
        ("opencode.event", {"id": "e", "type": "session.idle", "properties": {"sessionID": "s"}}),
    ],
)
def test_control_frames_cannot_masquerade_as_agent_events(name, payload):
    with pytest.raises(ValidationError):
        EventFrame(sequence=1, event=name, data=payload)


@pytest.mark.parametrize("payload", [{"nested": ["历史", {"bytes": "opaque"}]}, [1, 2], "opaque"])
def test_archive_payload_is_opaque_but_integrity_protected(payload):
    value = {
        "format": "new-agent/v1",
        "session_id": "s",
        "owner": {"user_id": "u"},
        "digest": digest(payload),
        "payload": payload,
    }
    assert SessionArchive.model_validate(value).payload == payload
    with pytest.raises(ValidationError, match="checksum"):
        SessionArchive.model_validate({**value, "payload": {"tampered": True}})


@pytest.mark.parametrize(
    "value",
    [
        {"transport": "http", "url": "https://mcp.test/api"},
        {"transport": "sse", "url": "http://localhost/events"},
        {"transport": "stdio", "command": ["python", "server.py"]},
    ],
)
def test_generic_mcp_transports_roundtrip(value):
    parsed = McpServer.model_validate(value)
    assert McpServer.model_validate_json(parsed.model_dump_json()) == parsed


@pytest.mark.parametrize(
    "value",
    [
        {"url": "file:///secret"},
        {"url": "http:///missing-host"},
        {"url": "https://mcp.test", "command": ["tool"]},
        {"transport": "stdio", "command": []},
        {"transport": "stdio", "command": [""]},
        {"transport": "stdio", "command": ["tool"], "url": "https://mcp.test"},
        {"transport": "native"},
    ],
)
def test_invalid_mcp_combinations_fail_closed(value):
    with pytest.raises(ValidationError):
        McpServer.model_validate(value)


def test_frozen_profile_validates_nested_message_and_part_payloads():
    schemas = {
        p.name: json.loads(p.read_text(encoding="utf-8"))
        for p in ROOT.glob("opencode-*.schema.json")
    }
    registry = Registry().with_resources(
        (name, Resource.from_contents(schema)) for name, schema in schemas.items()
    )
    validator = Draft202012Validator(schemas["opencode-v1-events.schema.json"], registry=registry)
    event = {
        "id": "e",
        "type": "message.part.updated",
        "properties": {
            "part": {
                "id": "prt_test",
                "messageID": "msg_test",
                "sessionID": "ses_test",
                "type": "text",
                "text": "完整快照",
            }
        },
    }
    validator.validate(event)
    broken = copy.deepcopy(event)
    del broken["properties"]["part"]["messageID"]
    assert list(validator.iter_errors(broken))
