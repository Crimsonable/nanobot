import time

import pytest
from pydantic import ValidationError

from agent_backend.config import BucketSettings, ControlConfig, Frontend, FrontendSettings
from agent_backend.ingress import Inbound
from agent_backend.models import Submit
from container_up.server import create_app


@pytest.mark.parametrize(
    "field,value", [("epoch", 1), ("previous_turns", []), ("profile_id", "old")]
)
def test_submit_rejects_removed_session_fields(field, value):
    with pytest.raises(ValidationError, match="Extra inputs"):
        Submit.model_validate(
            {
                "request_id": "r",
                "chat_id": "chat",
                "identity": {"frontend_id": "web", "user_id": "alice"},
                "content": "hello",
                "deadline_at": time.time() + 60,
                field: value,
            }
        )


@pytest.mark.parametrize(
    "schema,values",
    [
        (ControlConfig, {"frontends": {}, "bucket_ids": ["b"]}),
        (ControlConfig, {"frontends": {}, "runtime_template": {}}),
        (BucketSettings, {"workspace_layout": "identity_hash"}),
        (FrontendSettings, {"frontend_id": "web", "provider": "web", "bucket": {}, "profiles": {}}),
        (FrontendSettings, {"id": "web", "provider": "web", "bucket": {}}),
        (
            FrontendSettings,
            {
                "frontend_id": "qxt",
                "provider": "qxt",
                "bucket": {},
                "channel": {"attachment_delivery": "media"},
            },
        ),
        (
            FrontendSettings,
            {
                "frontend_id": "qxt",
                "provider": "qxt",
                "bucket": {},
                "channel": {"APP_ID": "legacy"},
            },
        ),
    ],
)
def test_configuration_rejects_deleted_fields(schema, values):
    with pytest.raises(ValidationError):
        schema.model_validate(values)


@pytest.mark.parametrize("schema,fields", [(Frontend, {}), (FrontendSettings, {"frontend_id": "old", "bucket": {}})])
def test_retired_channel_is_rejected_at_configuration_load(schema, fields):
    with pytest.raises(ValidationError) as exc:
        schema.model_validate({**fields, "provider": "feishu"})
    assert exc.value.errors()[0]["loc"] == ("provider",)


def test_chat_id_defaults_when_absent_or_blank():
    values = {"user_id": "alice", "content": "hello"}
    assert Inbound.model_validate(values).chat_id == "default"
    assert Inbound.model_validate({**values, "chat_id": ""}).chat_id == "default"
    assert Inbound.model_validate({**values, "chat_id": None}).chat_id == "default"


def test_unknown_inbound_fields_are_ignored():
    values = {
        "user_id": "alice",
        "content": "hello",
        "chat_id": "c1",
        "raw": {"legacy": True},
        "frontend_id": "web",
    }
    assert Inbound.model_validate(values).chat_id == "c1"


def test_only_canonical_cu_routes_remain(tmp_path):
    app = create_app(ControlConfig(state_root=tmp_path, frontends={}))
    try:
        paths = {route.path for route in app.routes}
        assert not any(path.startswith("/api/") for path in paths)
        assert "/internal/attachments/upload" not in paths
        assert {
            "/internal/submit/{frontend_id}",
            "/internal/requests/{frontend_id}/{request_id}",
        } <= paths
        assert not any(path.startswith(("/inbound", "/requests", "/subscribe")) for path in paths)
    finally:
        app.state.service.db.close()
