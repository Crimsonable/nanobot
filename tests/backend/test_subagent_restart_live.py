"""Exercise a lost background worker against the pinned foreground server."""
import asyncio
import json
import os
import sys

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from test_native_buckets_live import native_process, port, running
from test_opencode_upgrade_live import bucket, frames, request_for
from test_request_model_live import provider_events

from agent_backend.adapter_client import AdapterClient
from agent_backend.models import uid

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not os.getenv("OPENCODE_TEST_BINARY"),
                                reason="requires Linux and the native OpenCode executable")


@pytest.mark.parametrize("restart", [False, True], ids=["quiet-worker", "worker-lost-on-restart"])
async def test_running_subagent_recovers_without_reposting(tmp_path, monkeypatch, restart):
    listen = port()
    config = bucket(tmp_path, listen)
    settings = config.common_root / "web/config/opencode-server.json"
    data = json.loads(settings.read_text())
    data["agents"] = {"worker": {"mode": "subagent", "description": "test worker"}}
    settings.write_text(json.dumps(data))
    workspace = config.workspace_root / "web/alice"
    workspace.mkdir(parents=True)
    model = FastAPI()
    started, release = asyncio.Event(), asyncio.Event()
    prompts = []
    monkeypatch.setattr("agent_adapter.drivers.opencode.jobs.ORPHAN_GRACE_SECONDS", .3)
    monkeypatch.setattr("agent_adapter.service.RECONCILE_SECONDS", .2)

    @model.post("/v1/chat/completions")
    async def complete(request: Request):
        body = await request.json()
        users = [m for m in body["messages"] if m["role"] == "user"]
        text = str(users[-1]["content"]) if users else ""
        events = provider_events("openai-compatible", body["model"])
        child = text.startswith("You are a subagent") or text == "hold child"
        if child:
            prompts.append("child")
        elif text == "delegate" and not any(m["role"] == "tool" for m in body["messages"]):
            prompts.append("parent")
            events[0]["choices"][0]["delta"] = {"tool_calls": [{"index": 0, "id": "worker-1",
                "type": "function", "function": {"name": "subagent", "arguments": json.dumps({
                    "agent": "worker", "description": "hold worker", "prompt": "hold child"})}}]}
            events[-1]["choices"][0]["finish_reason"] = "tool_calls"

        async def stream():
            yield "data: " + json.dumps(events[0]) + "\n\n"
            if child:
                started.set()
                await release.wait()
            yield "data: " + json.dumps(events[-1]) + "\n\ndata: [DONE]\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream")

    item = request_for(uid("ses_"), "delegate").model_copy(update={"deadline_at": None})
    async with running(model, listen):
        try:
            async with native_process(config) as (native, endpoint):
                client = AdapterClient(endpoint)
                try:
                    await client.create_session(item.session_id, workspace, item.session_owner)
                    await client.submit(item.model_dump(mode="json"))
                    await asyncio.wait_for(started.wait(), 25)
                    await asyncio.sleep(1)
                    assert (await client.snapshot(item.request_id)).result is None
                    assert await native.busy()
                    assert any(j["kind"] == "subagent" for j in await native.list_jobs())
                    if not restart:
                        release.set()
                        result = await asyncio.wait_for(frames(client, item.request_id), 20)
                        assert sum(b"event: adapter.result\n" in f for f in result) == 1
                        assert (await client.snapshot(item.request_id)).result.status == "completed"
                        assert prompts == ["parent", "child"]
                        assert not await native.busy()
                        return
                finally:
                    await client.close()
        finally:
            release.set()

        async with native_process(config) as (native, endpoint):
            client = AdapterClient(endpoint)
            try:
                result = await asyncio.wait_for(frames(client, item.request_id), 20)
                assert sum(b"event: adapter.result\n" in f for f in result) == 1
                terminal = (await client.snapshot(item.request_id)).result
                assert terminal.status == "failed" and terminal.error == "NATIVE_SUBAGENT_INTERRUPTED"
                assert prompts == ["parent", "child"]
                assert not await native.busy()
                follow = request_for(item.session_id, "follow up")
                await client.submit(follow.model_dump(mode="json"))
                await frames(client, follow.request_id)
                assert (await client.snapshot(follow.request_id)).result.status == "completed"
                assert await frames(client, item.request_id) == result
            finally:
                await client.close()
