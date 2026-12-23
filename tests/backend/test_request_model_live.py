"""Exercise the pinned native drivers using local, deterministic provider streams."""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from test_native_buckets_live import native_process, port, running

from agent_backend.config import BucketConfig
from agent_backend.models import uid
from agent_backend.request_model import RequestModel, RequestModelStore


def provider_events(protocol, model):
    if protocol == "anthropic":
        return [
            {"type": "message_start", "message": {"id": "test", "type": "message", "role": "assistant", "model": model,
                "content": [], "stop_reason": None, "usage": {"input_tokens": 1, "output_tokens": 0}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "local reply"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
    if protocol == "google":
        return [{"candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": "local reply"}]},
                                  "finishReason": "STOP"}],
                 "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2, "totalTokenCount": 3}}]
    if protocol == "openai":
        item = {"id": "output", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": "local reply", "annotations": []}]}
        return [
            {"type": "response.created", "response": {"id": "response", "status": "in_progress", "model": model, "output": []}},
            {"type": "response.output_item.added", "output_index": 0, "item": {**item, "content": []}},
            {"type": "response.content_part.added", "item_id": "output", "output_index": 0, "content_index": 0,
             "part": {"type": "output_text", "text": "", "annotations": []}},
            {"type": "response.output_text.delta", "item_id": "output", "output_index": 0, "content_index": 0, "delta": "local reply"},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": "response", "status": "completed", "model": model,
             "output": [item], "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3}}},
        ]
    return [{"id": "test", "object": "chat.completion.chunk", "created": 1, "model": model,
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            for delta, finish in [({"content": "local reply"}, None), ({}, "stop")]]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux" or not os.environ.get("OPENCODE_TEST_BINARY"),
                    reason="requires the pinned Linux native executable")
@pytest.mark.parametrize("protocol", ["openai-compatible", "anthropic", "google", "openai"])
async def test_request_model_drivers_queue_default_and_workspace_skills(tmp_path, protocol):
    listen = port()
    endpoint = f"http://127.0.0.1:{listen}"
    common = tmp_path / "common/web"
    (common / "config").mkdir(parents=True)
    (common / "app").mkdir()
    permissions = common / "config/permissions.yaml"
    permissions.write_text("{}")
    model_file = common / "config/opencode.json"
    model_file.write_text(json.dumps({"update": "disable", "snapshots": False,
        "skills": [".agents/skills"], "model": "test/default",
        "agents": {"worker": {"mode": "subagent", "description": "Model inheritance proof"}},
        "providers": {"test": {
            "package": "@opencode/ai/providers/openai-compatible",
            "headers": {"x-private-frontend": "default-header-secret"},
            "settings": {"baseURL": endpoint + "/default/v1", "apiKey": "default-key"},
            "models": {"default": {"limit": {"context": 32768, "output": 8192}}}}}}))
    config = BucketConfig(frontend_id="web", bucket_id="test", common_root=tmp_path / "common",
        workspace_root=tmp_path / "users", state_root=tmp_path / "state", permissions_file=permissions,
        adapter={"port": port(), "context_root": tmp_path / "context", "driver_options": {"binary": os.environ["OPENCODE_TEST_BINARY"], "port": port(), "config_file": model_file,
                  "plugin_dir": Path(__file__).resolve().parents[2] / "opencode_plugin"}})
    workspace = config.workspace_root / "web/alice"
    skill = workspace / ".agents/skills/local-proof/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: local-proof\ndescription: Local skill proof\n---\nLocal skill body")
    (workspace / "AGENTS.md").write_text("Business rule for OpenCode customers.")
    (workspace / "opencode.json").write_text('{"model":"unavailable/must-not-load"}')
    service = FastAPI()
    calls, started, release = [], asyncio.Event(), asyncio.Event()

    @service.post("/{provider}/{rest:path}")
    async def completion(provider: str, rest: str, request: Request):
        body = await request.json()
        calls.append({"provider": provider, "path": rest, "body": body, "headers": dict(request.headers)})
        async def stream():
            if provider != "default":
                started.set()
                await release.wait()
            events = provider_events(provider, body.get("model", "requested-model"))
            users = [message for message in body.get("messages", []) if message["role"] == "user"]
            if (provider == "openai-compatible" and users and "FIRST" in str(users[-1]["content"])
                    and not any(message["role"] == "tool" for message in body["messages"])):
                events[0]["choices"][0]["delta"] = {"tool_calls": [{"index": 0, "id": "child-call", "type": "function",
                    "function": {"name": "subagent", "arguments": json.dumps({"agent": "worker",
                        "description": "Check inherited model", "prompt": "CHILD_MODEL_PROOF"})}}]}
                events[-1]["choices"][0]["finish_reason"] = "tool_calls"
            for event in events:
                yield ("event: " + event["type"] + "\n" if "type" in event else "") + "data: " + json.dumps(event) + "\n\n"
            if provider in {"default", "openai-compatible"}:
                yield "data: [DONE]\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream")

    async with running(service, listen), native_process(config) as (native, _):
        sid = uid("ses_")
        await native.create_session(sid, workspace, {"frontend_id": "web", "user_id": "alice", "identity_id": "test"})
        selection = (await native.session(sid)).get("model")
        store = RequestModelStore(config.state_root)
        ref = store.save("first", RequestModel(provider=protocol, baseURL=endpoint + "/" + protocol + "/v1",
            apiKey="override-key", model="requested-model", name="Display name",
            reasoningEffort="high" if protocol in {"openai-compatible", "openai"} else None,
            inputModalities=["text"], outputModalities=["text"]))
        await native.submit({"session_id": sid, "message_id": uid("msg_")}, "FIRST",
            {"request_id": "first", "deadline_at": time.time() + 60, "model_config_ref": ref})
        await asyncio.wait_for(started.wait(), 20)
        # No plugin/model catalogue warm-up before the first prompt.
        assert calls[0]["provider"] == protocol
        skills = await native.call("GET", "/api/skill", params={"location[directory]": str(workspace)})
        skill_ids = {skill["id"] for skill in skills["data"]}
        assert "local-proof" in skill_ids and skill_ids.isdisjoint({"opencode", "report"})
        # Enqueue the default request while the first model call is still streaming.
        await native.submit({"session_id": sid, "message_id": uid("msg_")}, "SECOND",
            {"request_id": "second", "deadline_at": time.time() + 60})
        peer_sid = None
        if protocol == "openai-compatible":
            peer = config.workspace_root / "web/bob"
            peer.mkdir(parents=True)
            peer_sid = uid("ses_")
            await native.create_session(peer_sid, peer, {"frontend_id": "web", "user_id": "bob", "identity_id": "bob"})
            peer_ref = store.save("peer", RequestModel(provider=protocol, baseURL=endpoint + "/" + protocol + "/v1",
                apiKey="peer-key", model="peer-model"))
            await native.submit({"session_id": peer_sid, "message_id": uid("msg_")}, "PEER",
                {"request_id": "peer", "deadline_at": time.time() + 60, "model_config_ref": peer_ref})
        release.set()
        async with asyncio.timeout(25):
            while True:
                history = (await native.call("GET", f"/api/session/{sid}/message"))["data"]
                if any(message["type"] == "assistant" and message.get("finish")
                       and message["model"]["id"] == "default" for message in history):
                    break
                await asyncio.sleep(.1)
        overridden = [call for call in calls if call["provider"] == protocol]
        defaults = [call for call in calls if call["provider"] == "default"]
        assert overridden and defaults
        model_inputs = [json.dumps(call["body"]) for call in overridden]
        assert any("<id>local-proof</id>" in body for body in model_inputs)
        primary_inputs = [body for body in model_inputs if "<id>local-proof</id>" in body]
        for body in primary_inputs:
            if protocol == "openai-compatible":
                assert json.loads(body)["reasoning_effort"] == "high"
            if protocol == "openai":
                assert json.loads(body)["reasoning"]["effort"] == "high"
            assert "running in pcc_agent" in body
            assert "Prefer /tmp/pcc_agent " in body
            assert "tools.pcc_agent.session.move" in body or "tools.pcc_agent.session_move" in body
            assert "Business rule for OpenCode customers." in body
        for body in model_inputs:
            assert "<id>opencode</id>" not in body and "<id>report</id>" not in body
        auth = "x-api-key" if protocol == "anthropic" else "x-goog-api-key" if protocol == "google" else "authorization"
        for call in overridden:
            key = "peer-key" if call["body"].get("model") == "peer-model" else "override-key"
            assert call["headers"][auth] == ("Bearer " if auth == "authorization" else "") + key
            assert "default-key" not in json.dumps(call) and "default-header-secret" not in json.dumps(call)
            assert call["body"].get("model") in {"requested-model", "peer-model"} if protocol != "google" else "requested-model" in call["path"]
        assert all(call["headers"]["authorization"] == "Bearer default-key" and call["body"]["model"] == "default" for call in defaults)
        assert all("reasoning_effort" not in call["body"] for call in defaults)
        assert "override-key" not in json.dumps(history)
        assert (await native.session(sid)).get("model") == selection
        if peer_sid:
            async with asyncio.timeout(20):
                while True:
                    peer_history = (await native.call("GET", f"/api/session/{peer_sid}/message"))["data"]
                    if any(message["type"] == "assistant" and message.get("finish") for message in peer_history):
                        break
                    await asyncio.sleep(.1)
            children = await native.children(sid)
            assert len(children) == 1
            child_history = (await native.call("GET", f"/api/session/{children[0]['id']}/message"))["data"]
            child_input = next(message for message in child_history if message["type"] == "user")
            assert child_input["metadata"]["managed"]["model_config_ref"] == ref
            assert any(message["type"] == "assistant" and message["model"]["id"].endswith(ref) for message in child_history)
            assert any(call["body"].get("model") == "peer-model" and call["headers"]["authorization"] == "Bearer peer-key" for call in calls)
