import asyncio
import json
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from support import configure_pool, message_id

from agent_backend.config import BucketSettings, ControlConfig, GatewaySettings
from agent_backend.ingress import Inbound
from agent_backend.request_model import RequestModel, RequestModelStore
from channel_gateway.channel_service import ChannelService
from channel_gateway.server import ControlClient
from channel_gateway.server import create_app as gateway_app
from container_up.server import create_app as control_app

MODEL = {"provider": "openai-compatible", "baseURL": "https://model.example/v1",
         "apiKey": "test-request-secret", "model": "requested-model"}
CUSTOM = {
    **MODEL, "name": "Display name", "contextWindow": 1048576, "maxOutputTokens": 327680,
    "reasoningEffort": "high", "inputModalities": ["text", "image", "pdf"],
    "outputModalities": ["text", "audio"],
}


def test_model_contract_and_encrypted_restart_safe_storage(tmp_path):
    inbound = Inbound(user_id="alice", content="hello", model_config=MODEL)
    assert inbound.wire()["model_config"]["apiKey"] == MODEL["apiKey"]
    assert MODEL["apiKey"] not in repr(inbound)
    assert MODEL["apiKey"] not in inbound.model_dump_json()
    assert "model_config" not in Inbound(user_id="alice", content="hi").wire()
    model = inbound.model_override
    assert model.wire() == {**MODEL, "contextWindow": 32768, "maxOutputTokens": 8192}
    assert RequestModel(**MODEL, name=None, reasoningEffort=None,
                        inputModalities=None, outputModalities=None).wire() == model.wire()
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
    {"name": " "}, {"name": "a\nb"}, {"reasoningEffort": "unknown"}, {"reasoningEffort": 2},
    {"inputModalities": []}, {"inputModalities": ["text", "text"]}, {"outputModalities": "text"},
    {"outputModalities": ["unknown"]}, {"settings": {"reasoningEffort": "high"}},
    {"modalities": {"input": ["text"]}}, {"limit": {"context": 32768}},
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
        ChannelService(config), remote)
    gw.state.service.deliver = AsyncMock()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gw), base_url="http://gateway") as http:
            body = {"request_id": "override", "user_id": "alice", "content": "hello", "model_config": MODEL}
            original_submit = remote.submit
            remote.submit = AsyncMock(side_effect=httpx.ConnectError("offline"))
            response = await http.post("/inbound/web", json=body)
            assert response.status_code == 503, response.text
            assert not gw.state.service.db.records("request")
            assert not (tmp_path / "gateway/request-models").exists()
            remote.submit = original_submit
            response = await http.post("/inbound/web", json=body)
            assert response.status_code == 200, response.text
            record = cu.state.service.db.get("request", "override")
            native = await cu.state.service.pool.client(record["bucket_id"])
            metadata = native.inputs[message_id(record)]
            state_root = native.service.config.state_root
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
            assert "model_config_ref" not in native.inputs[message_id(default_row)]
            assert default_row["submit"]["session_id"] == record["submit"]["session_id"]

            # Exercise the sync route and both encrypted stores, stopping before model generation.
            gw.state.service.wait = AsyncMock(return_value={"status": "completed"})
            sync = {**body, "request_id": "sync-custom", "model_config": CUSTOM}
            for _ in range(2):
                response = await http.post("/inbound-sync/web", json=sync)
                assert response.status_code == 200, response.text
            row = cu.state.service.db.get("request", sync["request_id"])
            ref = native.inputs[message_id(row)]["model_config_ref"]
            assert RequestModelStore(state_root).load(ref).wire() == CUSTOM
            assert cu.state.service.request_models.load(ref).wire() == CUSTOM
            assert CUSTOM["apiKey"] not in json.dumps(row)
            for patch in [{"name": "Changed"}, {"reasoningEffort": "low"},
                          {"inputModalities": ["text"]}, {"outputModalities": ["text"]}]:
                changed = {**sync, "model_config": {**CUSTOM, **patch}}
                assert (await http.post("/inbound-sync/web", json=changed)).status_code == 409
            invalid = await http.post("/inbound-sync/web", json={
                **sync, "model_config": {**CUSTOM, "modalities": {"input": ["text"]}},
            })
            assert invalid.status_code == 422 and CUSTOM["apiKey"] not in invalid.text
    finally:
        await gw.state.service.intake.close()
        await asyncio.gather(*gw.state.service.tasks, return_exceptions=True)
        await remote.close()
        for native in manager.natives.values():
            await native.close()
        cu.state.service.db.close()
        gw.state.service.db.close()
