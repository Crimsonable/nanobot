"""Real Gateway -> CU -> Adapter -> OpenCode with a local model, plus restart replay."""
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from test_native_buckets_live import native_process, port, running
from test_request_model_live import provider_events

from agent_backend.adapter_client import AdapterClient
from agent_backend.config import BucketConfig, ControlConfig, GatewaySettings, StorageConfig
from channel_gateway.server import create_app as gateway_app
from container_up.server import create_app as control_app


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux" or not os.environ.get("OPENCODE_TEST_BINARY"),
    reason="requires the pinned Linux executable")
@pytest.mark.parametrize("override", [False, True])
async def test_complete_protocol_chain_and_restart_replay(tmp_path, caplog, override):
    caplog.set_level("INFO", logger="request_timing")
    model_port, cu_port, gw_port = port(), port(), port()
    common = tmp_path / "common"
    private = common / "web/config"
    private.mkdir(parents=True)
    (common / "web/app").mkdir()
    permissions = private / "permissions.yaml"
    permissions.write_text("{}")
    (private / "opencode-server.json").write_text(json.dumps({"update": "disable", "snapshots": False,
        "model": "test/local", "providers": {"test": {"package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{model_port}/v1", "apiKey": "local-only"},
            "models": {"local": {"limit": {"context": 32768, "output": 8192}}}}}}))
    config = BucketConfig(bucket_id="b", frontend_id="web", common_root=common,
        workspace_root=tmp_path / "users", state_root=tmp_path / "bucket",
        permissions_file=permissions,
        gateway_url=f"http://127.0.0.1:{gw_port}", control_url=f"http://127.0.0.1:{cu_port}", adapter={"port": port(),
            "context_root": tmp_path / "context", "driver_options": {
                "port": port(), "binary": os.environ["OPENCODE_TEST_BINARY"],
                "plugin_dir": Path(__file__).resolve().parents[2] / "opencode_plugin"}})
    model = FastAPI()
    model_calls = []
    workspace = config.workspace_root / "web/alice"
    project = workspace / "projects" / "巡检"
    project.mkdir(parents=True)
    (project / "report.txt").write_text("published through adapter")
    (project / "AGENTS.md").write_text("Project rule for the live test.")

    @model.post("/v1/chat/completions")
    async def complete(request: Request):
        body = await request.json()
        model_calls.append(body)

        async def stream():
            events = provider_events("openai-compatible", body["model"])
            users = [m for m in body["messages"] if m["role"] == "user"]
            if users and users[-1]["content"] == "hello" and not any(m["role"] == "tool" for m in body["messages"]):
                events[0]["choices"][0]["delta"] = {"tool_calls": [{"index": 0, "id": "publish-proof",
                    "type": "function", "function": {"name": "publish_attachment",
                        "arguments": json.dumps({"files": [{"path": "report.txt"}]})}}]}
                events[-1]["choices"][0]["finish_reason"] = "tool_calls"
            for event in events:
                yield "data: " + json.dumps(event) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    control = ControlConfig(state_root=tmp_path / "cu", frontends={"web": {"provider": "web"}},
        bucket_templates={"web": config}, frontend_idle_ttl_seconds={"web": 0})
    control.frontends["web"].attachment_storage = StorageConfig(endpoint="http://local-storage",
        bucket="test", access_key="test", secret_key="test", public_base_url="https://files.test")
    cu = control_app(control)
    service = cu.state.service
    gw = gateway_app(control, GatewaySettings(state_root=tmp_path / "gw",
        control_url=f"http://127.0.0.1:{cu_port}"))
    uploaded = []
    gw.state.service.channels.parser("web", "web").storage_client = lambda _: SimpleNamespace(
        upload_fileobj=lambda stream, *args, **kwargs: uploaded.append(stream.read()))
    async with running(model, model_port):
        async with native_process(config) as (_, endpoint):
            service.db.put("bucket", "b", {"bucket_id": "b", "frontend_id": "web", "behavior": "pool",
                "owner": None, "status": "running", "password": endpoint["token"],
                "adapter": endpoint, "last_active_at": time.time()})
            service.pool.manager.exists = AsyncMock(return_value=True)
            service.pool.manager.endpoint = AsyncMock(return_value=endpoint)
            service.pool.manager.ensure = AsyncMock()
            async with running(cu, cu_port), running(gw, gw_port):
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gw_port}", timeout=45) as http:
                    body = {"request_id": "r", "user_id": "alice", "content": "hello", "stream": True,
                            "project_path": str(project)}
                    if override:
                        body["model_config"] = {
                            "provider": "openai-compatible", "baseURL": f"http://127.0.0.1:{model_port}/v1",
                            "apiKey": "local-override-secret", "model": "requested-model", "name": "Display name",
                            "contextWindow": 1048576, "maxOutputTokens": 327680, "reasoningEffort": "high",
                            "inputModalities": ["text", "image"], "outputModalities": ["text"],
                        }
                    response = await http.post("/inbound-sync/web", json=body)
                    assert response.status_code == 200, response.text
                    if override:
                        assert "local-override-secret" not in response.text
                        assert any(call.get("model") == "requested-model" and call.get("reasoning_effort") == "high"
                                   and call.get("tools") for call in model_calls)
                    assert 'event: adapter.event' in response.text
                    assert 'event: opencode.event' not in response.text
                    frames = response.text.split("\n\n")
                    final = next(f for f in frames if "event: adapter.result" in f)
                    result = json.loads(next(line[6:] for line in final.splitlines() if line.startswith("data: ")))
                    assert result["status"] == "completed" and result["content"] == "local reply"
                    assert len(result["attachments"]) == 1, [c["messages"] for c in model_calls]
                    assert uploaded == [b"published through adapter"]
                    assert any("Project rule for the live test." in str(m["content"])
                               for call in model_calls for m in call["messages"] if m["role"] == "system")
                    async with asyncio.timeout(10):
                        while not service.db.get("request", "r").get("result"):
                            await asyncio.sleep(0.1)
                    assert "native" not in service.db.get("request", "r")
                    assert not gw.state.service.db.records("request")
                    async with httpx.AsyncClient(base_url=endpoint["url"], headers={"Authorization": "Bearer " + endpoint["token"]}) as direct:
                        original = await direct.get("/v1/requests/r/events/stream")
                    assert original.content == response.content
                    cursor = [line[4:] for line in response.text.splitlines() if line.startswith("id: ")][-1]
                    resumed = await http.get("/requests/web/r/events", headers={"Last-Event-ID": cursor})
                    assert resumed.status_code == 200 and resumed.content == b""
                    committed = [f + b"\n\n" for f in original.content.split(b"\n\n") if f.startswith(b"id: ")]
                    halfway = len(committed) // 2
                    headers = {"Last-Event-ID": committed[halfway - 1].splitlines()[0][4:].decode()}
                    calls_before = list(model_calls)
                    for mode in ("snapshot", "get-stream", "post-stream"):
                        old = service.db.get("bucket", "b")
                        service.db.put("bucket", "b", {**old, "status": "idle", "adapter": None})
                        service.pool.manager.ensure.reset_mock()
                        if mode == "snapshot":
                            queried = await http.get("/requests/web/r")
                            assert queried.status_code == 200 and queried.json()["content"] == result["content"]
                        else:
                            if mode == "get-stream":
                                queried = await http.get("/requests/web/r/events", headers=headers)
                            else:
                                queried = await http.post("/inbound-sync/web", headers=headers, json=body)
                            assert queried.status_code == 200 and queried.content == b"".join(committed[halfway:])
                        service.pool.manager.ensure.assert_awaited_once_with("b", "web", endpoint["token"], allow_create=False)
                        assert service.db.get("bucket", "b")["status"] == "running"
                    assert model_calls == calls_before
            client = AdapterClient(endpoint)
            first = await client.events("r")
            assert first["events"][-1]["event"] == "adapter.result"
            await client.close()
        async with native_process(config) as (_, endpoint):
            client = AdapterClient(endpoint)
            try:
                assert (await client.request("r"))["status"] == "completed"
                assert await client.events("r") == first
            finally:
                await client.close()
    marks = [json.loads(r.getMessage().removeprefix("request_timing ")) for r in caplog.records
             if r.name == "request_timing"]
    stages = [m["stage"] for m in marks]
    for stage in ("gateway_inbound", "gateway_dispatch", "bucket_ready", "adapter_accepted",
                  "first_text_committed", "stream_first_text", "adapter_terminal", "stream_result"):
        assert stages.count(stage) == 1
    assert all(m["request_id"] == "r" for m in marks)
    assert marks[stages.index("bucket_ready")]["bucket_start"] == "warm"
    assert marks[stages.index("first_text_committed")]["sequence"] == marks[stages.index("stream_first_text")]["sequence"]
