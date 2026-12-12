"""Regression checks for the bucket Adapter implementation (not a driver conformance suite)."""
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from support import LocalAdapter

from agent_backend.config import BucketConfig
from agent_backend.journal import Journal
from agent_backend.models import Identity, Submit
from agent_backend.protocol import EventFrame, Resources
from agent_adapter.service import AdapterService
from agent_adapter.drivers.opencode.driver import OpenCodeDriver
from scripts.migrate_agent_adapter import convert_configuration, migrate_control


def runtime(tmp_path):
    own = tmp_path / "common/web/config"
    own.mkdir(parents=True)
    (own / "opencode-server.json").write_text("{}")
    return BucketConfig(bucket_id="b", frontend_id="web", state_root=tmp_path / "state",
        common_root=tmp_path / "common", workspace_root=tmp_path / "users",
        adapter={"context_root": tmp_path / "context", "resources_file": own / "agent-resources.json"})


async def request(adapter):
    identity = Identity(frontend_id="web", user_id="alice")
    await adapter.create_session("ses_test", adapter.service.config.workspace_root / "web/alice",
        {**identity.model_dump(), "identity_id": identity.identity_id, "chat_id": "chat"})
    value = Submit(request_id="r", session_id="ses_test", identity=identity, chat_id="chat",
        content="hello", deadline_at=time.time() + 60).model_dump(mode="json")
    await adapter.submit(value)
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_names", [False, True])
async def test_adapter_restart_replays_durable_events_without_reexecution(tmp_path, legacy_names):
    adapter = LocalAdapter(runtime(tmp_path))
    try:
        value = await request(adapter)
        await adapter.submit(value)
        with pytest.raises(httpx.HTTPStatusError) as error:
            await adapter.submit({**value, "content": "changed"})
        assert error.value.response.status_code == 409
        adapter.native.answer({"submit": value, "request_id": "r"})
        first = await adapter.events("r")
        assert first["events"][-1]["event"] == "adapter.result"
        assert "adapter.event" in {frame["event"] for frame in first["events"]}
        for frame in first["events"]:
            EventFrame.model_validate(frame)
        assert not (await adapter.status())["busy"]
        if legacy_names:
            adapter.service.db.db.execute("UPDATE adapter_events SET name='opencode.event' WHERE name='adapter.event'")
        adapter.service.db.close()
        adapter.service = AdapterService(adapter.service.config, adapter.driver)
        adapter.app.state.service.db = adapter.service.db
        assert (await adapter.request("r"))["result"]["content"] == "done"
        assert (await adapter.events("r")) == first
        assert len(adapter.native.submissions) == 1
        replay = await adapter.http.get("/v1/requests/r/events/stream")
        assert "event: adapter.event\n" in replay.text
        assert "event: opencode.event\n" not in replay.text
        cursor = first["last_sequence"]
        response = await adapter.http.get("/v1/requests/r/events/stream", headers={"Last-Event-ID": str(cursor)})
        assert response.status_code == 200 and response.text == ""
        assert (await adapter.http.post("/v1/requests/r/collected")).status_code == 404
        assert not (await adapter.status())["busy"]
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_adapter_auth_scope_and_resource_override(tmp_path):
    adapter = LocalAdapter(runtime(tmp_path))
    try:
        assert (await adapter.http.get("/v1/health", headers={"Authorization": "Bearer wrong"})).status_code == 401
        await request(adapter)
        info = await adapter.session("ses_test")
        info["owner"]["user_id"] = "bob"
        response = await adapter.http.put("/v1/sessions/other", json={"owner": info["owner"], "workspace": info["workspace"]})
        assert response.status_code == 403
        assert (await adapter.capabilities())["event_profile"] == "opencode-v1"
        desired = {"mcp_servers": {"proof": {"transport": "http", "url": "http://localhost:1234/mcp"}}}
        await adapter.configure(desired)
        adapter.service.config.adapter.resources_file.write_text('{"mcp_servers":{}}')
        assert await adapter.service.desired_resources() == Resources.model_validate(desired)
        assert json.loads(adapter.driver.effective_config.read_text())["mcp"]["servers"]["proof"]["type"] == "remote"
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_driver_refuses_to_start_without_pool_policy(tmp_path):
    driver = OpenCodeDriver(runtime(tmp_path), "callback")
    try:
        with pytest.raises(RuntimeError, match="permissions file"):
            await driver.start()
        assert driver.process is None
    finally:
        await driver.close()


@pytest.mark.asyncio
async def test_cancel_preserves_partial_output_and_terminal_is_immutable(tmp_path):
    adapter = LocalAdapter(runtime(tmp_path))
    try:
        value = await request(adapter)
        adapter.native.answer({"submit": value, "request_id": "r"}, text="partial", title=None)
        adapter.native.jobs = [{"id": "background"}]
        await adapter.events("r")  # Native work remains; output is already durable.
        adapter.native.jobs = []
        cancelled = await adapter.cancel("r")
        assert cancelled["result"]["status"] == "cancelled"
        assert cancelled["result"]["content"] == "partial" and cancelled["result"]["partial"]
        assert (await adapter.cancel("r", expired=True))["result"] == cancelled["result"]
    finally:
        await adapter.close()


def test_upper_services_do_not_import_engine_implementations():
    script = "import sys; import container_up.server, channel_gateway.server, asset_sync.__main__; assert not any(n.startswith('agent_adapter') for n in sys.modules)"
    subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2], check=True)


def test_upgrade_refuses_pending_work_and_preserves_completed_history(tmp_path):
    config = convert_configuration({"frontends": [{"frontend_id": "web", "provider": "web",
        "bucket": {"opencode": {"port": 4100}}}]})
    assert config["frontends"][0]["bucket"]["adapter"]["port"] == 4100
    path = tmp_path / "control.sqlite"
    db = Journal(path)
    db.put("request", "r", {"request_id": "r", "native": {"session_id": "s"}})
    db.close()
    with pytest.raises(ValueError, match="drain"):
        migrate_control(path, apply=True)
    db = Journal(path)
    db.put("request", "r", {**db.get("request", "r"), "result": {"status": "completed"}})
    db.put("session", "s", {"session_id": "s", "bucket_id": "b"})
    db.close()
    migrate_control(path, apply=True)
    db = Journal(path)
    assert db.get("session", "s") == {"session_id": "s", "bucket_id": "b"}
    assert "native" not in db.get("request", "r")
    db.close()
    assert path.with_suffix(".sqlite.before-adapter").exists()
