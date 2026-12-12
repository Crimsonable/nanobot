"""Cross-version native history and request-local replay after losing a bucket process."""
import asyncio
import json
import logging
import os
import signal
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from test_native_buckets_live import native_process, port, running
from test_request_model_live import provider_events

from agent_backend.adapter_client import AdapterClient
from agent_backend.config import BucketConfig
from agent_backend.models import Identity, Submit, uid

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not os.getenv("OPENCODE_TEST_BINARY"),
                                reason="requires Linux and the native OpenCode executable")


def bucket(root, model_port):
    config_dir = root / "common/web/config"
    config_dir.mkdir(parents=True)
    (config_dir.parent / "app").mkdir()
    permissions = config_dir / "permissions.yaml"
    permissions.write_text("{}")
    (config_dir / "opencode-server.json").write_text(json.dumps({
        "update": "disable", "snapshots": False, "model": "test/local",
        "providers": {"test": {"package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{model_port}/v1", "apiKey": "local"},
            "models": {"local": {"limit": {"context": 32768, "output": 8192}}}}}}))
    return BucketConfig(bucket_id="upgrade", frontend_id="web", common_root=config_dir.parents[1],
        workspace_root=root / "users", state_root=root / "state", permissions_file=permissions,
        adapter={"port": port(), "context_root": root / "context", "driver_options": {
            "binary": os.environ["OPENCODE_TEST_BINARY"], "port": port(),
            "plugin_dir": Path(__file__).resolve().parents[2] / "opencode_plugin"}})


def request_for(sid, content):
    return Submit(request_id=uid("req_"), identity=Identity(frontend_id="web", user_id="alice"),
                  session_id=sid, chat_id="upgrade", content=content, deadline_at=time.time() + 90)


async def frames(client, rid, after=0):
    response = await client.http.get(f"/v1/requests/{rid}/events/stream",
                                     headers={"Last-Event-ID": str(after)}, timeout=45)
    response.raise_for_status()
    return [block for block in response.content.split(b"\n\n") if block.startswith(b"id: ")]


async def test_streaming_native_deltas_do_not_fetch_history_per_chunk(tmp_path):
    listen = port()
    config = bucket(tmp_path, listen)
    workspace = config.workspace_root / "web/alice"
    workspace.mkdir(parents=True)
    model, delivered = FastAPI(), asyncio.Queue()
    chunks = [f"chunk-{i} " for i in range(12)]
    history_reads = []

    @model.post("/v1/chat/completions")
    async def complete(request: Request):
        body = await request.json()

        async def stream():
            first, last = provider_events("openai-compatible", body["model"])
            if body.get("tools"):
                for text in chunks:
                    first["choices"][0]["delta"]["content"] = text
                    yield "data: " + json.dumps(first) + "\n\n"
                    # Require a separate observer pass for every chunk, independent of CPU speed.
                    await asyncio.wait_for(delivered.get(), 10)
            else:
                yield "data: " + json.dumps(first) + "\n\n"
            yield "data: " + json.dumps(last) + "\n\ndata: [DONE]\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    item = request_for(uid("ses_"), "stream chunks")

    async def count_history(request):
        if request.url.path == f"/api/session/{item.session_id}/message":
            history_reads.append(request.url.path)

    async with running(model, listen), native_process(config) as (native, endpoint):
        native.http.event_hooks["request"].append(count_history)
        client = AdapterClient(endpoint)
        try:
            await client.create_session(item.session_id, workspace, item.session_owner)
            await client.submit(item.model_dump(mode="json"))
            observed, reads = [], []
            async with client.http.stream("GET", f"/v1/requests/{item.request_id}/events/stream", timeout=30) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    payload = json.loads(line[6:])
                    if payload.get("type") == "message.part.delta":
                        observed.append(payload["properties"]["delta"])
                        reads.append(len(history_reads))
                        delivered.put_nowait(None)
            assert observed == chunks
            logging.getLogger(__name__).info("Native history reads at each delivered chunk: %s", reads)
            assert reads[-1] - reads[0] < len(chunks) - 1, reads
            assert (await client.snapshot(item.request_id)).result.content == "".join(chunks)
        finally:
            await client.close()


@pytest.mark.skipif(not os.getenv("OPENCODE_LEGACY_TEST_BINARY"), reason="requires the historical 2.3.2 binary")
async def test_232_history_migrates_in_place_and_restores_to_empty_251_bucket(tmp_path):
    listen = port()
    original = bucket(tmp_path / "source", listen)
    workspace = original.workspace_root / "web/alice"
    workspace.mkdir(parents=True)
    model, calls = FastAPI(), []

    @model.post("/v1/chat/completions")
    async def complete(request: Request):
        body = await request.json()
        calls.append(body["messages"])
        chunks = provider_events("openai-compatible", body["model"])
        return StreamingResponse(iter(["data: " + json.dumps(c) + "\n\n" for c in chunks] + ["data: [DONE]\n\n"]),
                                 media_type="text/event-stream")

    sid = uid("ses_")
    old = request_for(sid, "historical-232-turn")
    async with running(model, listen):
        original.adapter.driver_options["binary"] = os.environ["OPENCODE_LEGACY_TEST_BINARY"]
        async with native_process(original) as (native, endpoint):
            assert (await native.call("GET", "/api/info"))["version"].lstrip("v") == "2.3.2"
            client = AdapterClient(endpoint)
            try:
                await client.create_session(sid, workspace, old.session_owner)
                await client.submit(old.model_dump(mode="json"))
                before = await frames(client, old.request_id)
                assert (await client.request(old.request_id))["result"]["content"] == "local reply"
                archive = await client.export_session(sid)
                assert archive["format"] == "opencode-2.3.2"
            finally:
                await client.close()
        original.adapter.driver_options["binary"] = os.environ["OPENCODE_TEST_BINARY"]
        fresh = bucket(tmp_path / "target", listen)
        for config in (original, fresh):
            async with native_process(config) as (native, endpoint):
                assert (await native.call("GET", "/api/info"))["version"].lstrip("v") == "2.5.1"
                client = AdapterClient(endpoint)
                try:
                    target = config.workspace_root / "web/alice"
                    target.mkdir(parents=True, exist_ok=True)
                    if config is fresh:
                        await client.import_session(archive, target)
                    else:
                        assert await frames(client, old.request_id) == before
                    await client.verify_session(archive, target)
                    assert (await client.export_session(sid))["format"] == "opencode-2.5.1"
                    follow = request_for(sid, "follow-up-251")
                    await client.submit(follow.model_dump(mode="json"))
                    await frames(client, follow.request_id)
                    assert (await client.request(follow.request_id))["result"]["content"] == "local reply"
                    assert "historical-232-turn" in json.dumps(calls[-1]) and "local reply" in json.dumps(calls[-1])
                finally:
                    await client.close()


@asynccontextmanager
async def bucket_process(config):
    env = {**os.environ, "MANAGED_BUCKET": config.model_dump_json(), "ADAPTER_TOKEN": "local-restart"}
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "agent_adapter", env=env)
    client = AdapterClient({"url": f"http://127.0.0.1:{config.adapter.port}", "token": env["ADAPTER_TOKEN"]})
    try:
        async with asyncio.timeout(30):
            while proc.returncode is None:
                try:
                    if await client.ready():
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(.05)
            else:
                pytest.fail(f"adapter exited during startup ({proc.returncode})")
        yield proc, client
    finally:
        await client.close()
        if proc.returncode is None:
            proc.terminate()
        await asyncio.wait_for(proc.wait(), 20)


async def test_hard_restart_after_first_text_replays_exact_public_suffix(tmp_path):
    listen = port()
    config = bucket(tmp_path, listen)
    model, release = FastAPI(), asyncio.Event()
    calls = []

    @model.post("/v1/chat/completions")
    async def complete(request: Request):
        body = await request.json()
        calls.append(body)
        async def stream():
            first, last = provider_events("openai-compatible", body["model"])
            yield "data: " + json.dumps(first) + "\n\n"
            await release.wait()
            yield "data: " + json.dumps(last) + "\n\ndata: [DONE]\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream")

    item = request_for(uid("ses_"), "interrupt this stream")
    workspace = config.workspace_root / "web/alice"
    workspace.mkdir(parents=True)
    async with running(model, listen):
        async with bucket_process(config) as (proc, client):
            await client.create_session(item.session_id, workspace, item.session_owner)
            await client.submit(item.model_dump(mode="json"))
            prefix = []
            async with client.http.stream("GET", f"/v1/requests/{item.request_id}/events/stream", timeout=30) as stream:
                stream.raise_for_status()
                block = []
                async for line in stream.aiter_lines():
                    if line:
                        block.append(line)
                        continue
                    if block and block[0].startswith("id: "):
                        prefix.append("\n".join(block).encode())
                        payload = json.loads(block[2][6:])
                        if payload.get("type") == "message.part.delta" and payload["properties"]["delta"] == "local reply":
                            break
                    block = []
            assert prefix and b"message.part.delta" in prefix[-1]
            children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
            engines = [int(pid) for pid in children if os.getpgid(int(pid)) == int(pid)]
            assert len(engines) == 1
            proc.kill()
            os.killpg(engines[0], signal.SIGKILL)
            await proc.wait()
            release.set()
        async with bucket_process(config) as (_, client):
            cursor = int(prefix[-1].splitlines()[0][4:])
            suffix = await frames(client, item.request_id, cursor)
            full = await frames(client, item.request_id)
            assert prefix + suffix == full
            assert [int(f.splitlines()[0][4:]) for f in full] == list(range(1, len(full) + 1))
            assert sum(b"event: adapter.result\n" in f for f in full) == 1
            assert sum(b'"type": "message.part.delta"' in f and b'"delta": "local reply"' in f for f in full) == 1
            terminal = json.loads(full[-1].splitlines()[2][6:])
            assert terminal["status"] in {"failed", "cancelled"}, terminal
            # OpenCode also calls the model to generate a title. Only the agent turn carries tools.
            assert len([c for c in calls if c.get("tools") and any(
                m["role"] == "user" and m["content"] == item.content for m in c["messages"])]) == 1
            assert await frames(client, item.request_id, len(full)) == []
