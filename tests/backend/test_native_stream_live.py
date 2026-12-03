"""Verify native durable SSE replay through Gateway, using the pinned executable."""
import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_native_buckets_live import port

from agent_backend.config import ControlConfig, GatewaySettings
from channel_gateway.server import create_app


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux" or not os.environ.get("OPENCODE_TEST_BINARY"),
    reason="requires the pinned Linux executable")
async def test_native_session_log_is_unchanged_and_replays_after_gateway_restart(tmp_path):
    listen = port()
    config_file = tmp_path / "opencode.json"
    config_file.write_text(json.dumps({"update": "disable", "snapshots": False, "plugins": []}))
    env = {**os.environ, "HOME": str(tmp_path), "OPENCODE_CONFIG": str(config_file),
        "OPENCODE_CONFIG_PROJECT_DISABLE": "true", "OPENCODE_PASSWORD": "test-only"}
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        env[name] = str(tmp_path / name)
    log = (tmp_path / "server.log").open("w")
    process = await asyncio.create_subprocess_exec(os.environ["OPENCODE_TEST_BINARY"], "serve",
        "--hostname", "127.0.0.1", "--port", str(listen), cwd=tmp_path, env=env, stdout=log, stderr=log)
    endpoint = {"url": f"http://127.0.0.1:{listen}", "password": "test-only"}
    try:
        async with httpx.AsyncClient(base_url=endpoint["url"], auth=("opencode", "test-only"), trust_env=False) as native:
            async with asyncio.timeout(30):
                while True:
                    try:
                        info = await native.get("/api/info")
                        if info.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(.1)
            assert info.json()["version"].removeprefix("v") == "2.3.2"
            sid = "ses_gateway_native_stream"
            response = await native.post("/api/session", json={"id": sid, "location": {"directory": str(tmp_path)}})
            assert response.status_code == 200, response.text
            queued = await native.post(f"/api/session/{sid}/prompt", json={"id": "msg_gateway_stream",
                "text": "queued without running a model", "resume": False})
            assert queued.status_code == 200, queued.text
            path = f"/api/experimental/session/{sid}/log"
            original = await native.get(path, params={"after": "0", "follow": "false"})
            assert original.status_code == 200 and "text/event-stream" in original.headers["content-type"]
            frames = [json.loads(line[6:]) for line in original.text.splitlines() if line.startswith("data: ")]
            assert frames[-1]["type"] == "log.synced"
            cursor = frames[-1]["seq"]
            assert cursor > 0
            row = {"request_id": "r", "bucket_id": "b", "status": "accepted",
                "native": {"session_id": sid}, "submit": {"identity": {"frontend_id": "web", "user_id": "alice"},
                "chat_id": "chat", "metadata": {}}}
            control = SimpleNamespace(request=AsyncMock(return_value=row), bucket=AsyncMock(return_value={"opencode": endpoint}),
                close=AsyncMock(), submit=AsyncMock())
            config = ControlConfig(state_root=tmp_path / "cu", frontends={"web": {"provider": "web"}})
            for after in ("0", str(cursor)):
                app = create_app(config, GatewaySettings(state_root=tmp_path / "gw"),
                    SimpleNamespace(stop=AsyncMock()), control)
                try:
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
                        response = await http.get(f"/requests/web/r/events?after={after}&follow=false")
                    expected = await native.get(path, params={"after": after, "follow": "false"})
                    assert response.status_code == 200 and response.content == expected.content
                    assert not app.state.service.db.records("request")
                finally:
                    await app.state.service.close()
            control.submit.assert_not_awaited()
    finally:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
        log.close()
