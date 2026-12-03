import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import ValidationError
from support import configure_pool

from agent_backend.config import BucketSettings, ControlConfig, GatewaySettings
from agent_backend.ingress import Inbound
from agent_backend.request_model import RequestModel, RequestModelStore
from channel_gateway.server import ControlClient, create_app as gateway_app
from container_up.server import create_app as control_app


MODEL = {"provider": "openai-compatible", "baseURL": "https://model.example/v1",
         "apiKey": "test-request-secret", "model": "requested-model"}


def test_model_contract_and_encrypted_restart_safe_storage(tmp_path):
    inbound = Inbound(user_id="alice", content="hello", model_config=MODEL)
    assert inbound.wire()["model_config"]["apiKey"] == MODEL["apiKey"]
    assert MODEL["apiKey"] not in repr(inbound)
    assert MODEL["apiKey"] not in inbound.model_dump_json()
    assert "model_config" not in Inbound(user_id="alice", content="hi").wire()
    model = inbound.model_override
    store = RequestModelStore(tmp_path)
    reference = store.save("request", model)
    assert RequestModelStore(tmp_path).load(reference).wire() == model.wire()
    assert store.save("request", model) == reference
    for file in store.directory.iterdir():
        assert MODEL["apiKey"].encode() not in file.read_bytes()
        if os.name == "posix":
            assert file.stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError, match="cannot change"):
        store.save("request", RequestModel(**{**MODEL, "apiKey": "different"}))
    with pytest.raises(ValueError, match="invalid request model reference"):
        store.load("../other")
    file = store.directory / (reference + ".json")
    envelope = json.loads(file.read_text())
    envelope["tag"] = "AAAAAAAAAAAAAAAAAAAAAA=="
    file.write_text(json.dumps(envelope))
    with pytest.raises(ValueError, match="missing or unreadable"):
        store.load(reference)


@pytest.mark.parametrize("patch", [
    {"provider": "arbitrary-package"}, {"baseURL": "file:///tmp/secret"},
    {"baseURL": "https://key@example.test"}, {"baseURL": "https://example.test?key=secret"},
    {"apiKey": ""}, {"apiKey": "key\r\nx-header: bad"}, {"model": " "},
    {"contextWindow": 100, "maxOutputTokens": 101}, {"contextWindow": True},
])
def test_invalid_model_configuration(patch):
    with pytest.raises(ValidationError):
        RequestModel(**{**MODEL, **patch})


@pytest.mark.asyncio
async def test_gateway_control_native_roundtrip_retry_and_default(tmp_path):
    config = ControlConfig(state_root=tmp_path / "control", frontends={"web": {"provider": "web"}},
        bucket_templates={"web": BucketSettings(state_root=tmp_path / "runtime",
            workspace_root=tmp_path / "users", common_root=tmp_path / "common")})
    cu = control_app(config)
    manager = configure_pool(cu.state.service)
    remote = ControlClient(GatewaySettings())
    await remote.http.aclose()
    remote.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=cu), base_url="http://control")
    gw = gateway_app(config, GatewaySettings(state_root=tmp_path / "gateway"),
        SimpleNamespace(deliver=AsyncMock(), parsers={}), remote)
    gw.state.service.native.watch = Mock()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gw), base_url="http://gateway") as http:
            body = {"request_id": "override", "user_id": "alice", "content": "hello", "model_config": MODEL}
            original_submit = remote.submit
            remote.submit = AsyncMock(side_effect=httpx.ConnectError("offline"))
            response = await http.post("/inbound/web", json=body)
            assert response.status_code == 200, response.text
            row = gw.state.service.db.get("request", "override")
            assert not row["bucket_id"]
            # Reconstruct storage as a restarted service does; no credential in the journal.
            gw.state.service.request_models = RequestModelStore(tmp_path / "gateway")
            remote.submit = original_submit
            response = await http.post("/inbound/web", json=body)
            assert response.status_code == 200, response.text
            record = cu.state.service.db.get("request", "override")
            native = await cu.state.service.pool.client(record["bucket_id"])
            metadata = native.inputs[record["native"]["message_id"]]
            state_root = config.bucket_for("web").state_root / "web" / record["bucket_id"]
            assert RequestModelStore(state_root).load(metadata["model_config_ref"]).wire() == RequestModel(**MODEL).wire()
            assert set(metadata) == {"request_id", "deadline_at", "model_config_ref"}
            for service in [cu.state.service, gw.state.service]:
                assert MODEL["apiKey"] not in json.dumps(service.db.records("request"))
            assert MODEL["apiKey"] not in response.text
            again = await http.post("/inbound/web", json=body)
            assert again.status_code == 200 and len(native.inputs) == 1
            for patch in [{"apiKey": "changed"}, {"model": "changed"}]:
                changed = {**body, "model_config": {**MODEL, **patch}}
                assert (await http.post("/inbound/web", json=changed)).status_code == 409
                assert (await remote.http.post("/internal/submit/web", json=changed)).status_code == 409
            for model in [{"apiKey": MODEL["apiKey"]}, {**MODEL, "contextWindow": 1}]:
                invalid = await http.post("/inbound/web", json={**body, "model_config": model})
                assert invalid.status_code == 422 and MODEL["apiKey"] not in invalid.text
            default = await http.post("/inbound/web", json={"request_id": "default", "user_id": "alice", "content": "hello"})
            assert default.status_code == 200, default.text
            default_row = cu.state.service.db.get("request", "default")
            assert "model_config_ref" not in native.inputs[default_row["native"]["message_id"]]
            assert default_row["native"]["session_id"] == record["native"]["session_id"]
    finally:
        await remote.close()
        for native in manager.natives.values():
            await native.close()
        cu.state.service.db.close()
        gw.state.service.db.close()
