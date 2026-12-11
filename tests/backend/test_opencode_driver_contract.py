"""Native engine semantics that the generic driver harness must not emulate."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from adapter_harness import Harness, bucket_config

from agent_adapter.drivers.opencode.driver import OpenCodeDriver
from agent_adapter.drivers.opencode.observation import Turn, project_observation
from agent_adapter.drivers.opencode.transport import sse
from agent_backend.models import Submit
from agent_backend.protocol import Resources

pytestmark = pytest.mark.driver


@pytest_asyncio.fixture
async def opencode(tmp_path):
    h = Harness(bucket_config(tmp_path), "opencode")
    try:
        yield h
    finally:
        await h.close()


async def test_child_output_is_streamed_but_not_counted_in_root_reply_or_usage(opencode):
    h = opencode
    value = await h.enqueue()
    await h.service.poll("r")
    h.answer(text="root answer")
    native = h.native
    native.sessions["ses_child"] = {
        **copy.deepcopy(native.sessions["ses_contract"]),
        "id": "ses_child",
        "parentID": "ses_contract",
    }
    child = copy.deepcopy(native.history["ses_contract"][1])
    child.update(id="msg_child", content=[{"type": "text", "text": "child-only output"}])
    child["tokens"]["output"] = 999
    native.history["ses_child"] = [child]
    checkpoint = h.service.record("r")["checkpoint"]
    before = copy.deepcopy(checkpoint)
    observation = await h.driver.observe(Submit.model_validate(value), checkpoint)
    assert checkpoint == before  # Driver must not mutate a checkpoint before commit.
    assert observation.result.content == "root answer"
    assert observation.result.usage.output_tokens == 4
    parts = [e.properties["part"] for e in observation.events if e.type == "message.part.updated"]
    assert any(
        p.get("text") == "child-only output" and p["sessionID"] == "ses_child" for p in parts
    )
    replay = await h.driver.observe(Submit.model_validate(value), observation.checkpoint)
    assert replay.events == [] and replay.result == observation.result


async def test_queued_turn_boundary_does_not_mix_next_answer(opencode, monkeypatch):
    h = opencode
    for rid in ("r", "next"):
        await h.enqueue(rid)
        await h.service.poll(rid)
    h.answer("r", "first answer", idle=False)
    h.answer("next", "second answer")
    tree = AsyncMock(wraps=h.native.tree)
    monkeypatch.setattr(h.native, "tree", tree)
    await h.service.poll("r")
    tree.assert_awaited_once_with("ses_contract")
    await h.service.poll("next")
    assert h.service.snapshot("r")["result"]["content"] == "first answer"
    assert h.service.snapshot("next")["result"]["content"] == "second answer"


async def test_input_waiting_for_native_history_does_not_read_session_tree(opencode, monkeypatch):
    h = opencode
    value = await h.enqueue()
    checkpoint = h.service.record("r")["checkpoint"]
    h.native.inboxes["ses_contract"] = [{"id": checkpoint["native"]["message_id"]}]
    tree = AsyncMock(wraps=h.native.tree)
    monkeypatch.setattr(h.native, "tree", tree)
    observation = await h.driver.observe(Submit.model_validate(value), checkpoint)
    assert observation.events == [] and observation.result is None and observation.checkpoint == checkpoint
    tree.assert_not_awaited()


async def test_background_jobs_delay_completion_even_after_root_idle(opencode):
    h = opencode
    await h.enqueue()
    await h.service.poll("r")
    h.answer()
    h.native.jobs = [{"id": "job"}]
    assert await h.service.poll("r") is False
    assert (await h.status())["busy"] is True
    h.native.jobs = []
    assert await h.service.poll("r") is True


async def test_disconnect_recovery_uses_full_parts_without_fabricating_delta(opencode):
    h = opencode
    await h.enqueue()
    await h.service.poll("r")
    h.answer(text="full answer after disconnect")
    # No live events survived. Native persisted history alone must recover output.
    assert not h.driver.events
    await h.service.poll("r")
    events = [f["data"] for f in h.service.events("r", 0) if f["event"] == "adapter.event"]
    assert not any(e["type"] == "message.part.delta" for e in events)
    assert any(
        e["type"] == "message.part.updated"
        and e["properties"]["part"].get("text") == "full answer after disconnect"
        for e in events
    )
    assert h.service.snapshot("r")["result"]["content"] == "full answer after disconnect"
    sequence = h.service.record("r")["first_text_sequence"]
    first = h.service.events("r", sequence - 1)[0]["data"]["properties"]["part"]
    assert first["type"] == "text" and first["text"] == "full answer after disconnect"


def test_turn_boundaries_and_first_visible_root_text():
    history = [
        {"id": "u", "type": "user", "text": "input", "time": {"created": 1}},
        {"id": "a", "type": "assistant", "agent": "default", "model": {"providerID": "p", "id": "m"},
         "time": {"created": 3}},
        {"id": "u2", "type": "user", "time": {"created": 7}},
        {"id": "a2", "type": "assistant", "time": {"created": 9}},
    ]
    turn = Turn.from_history(history)
    assert (turn.start, turn.end, turn.has_next, turn.messages) == (3, 9, True, history[:2])
    assert Turn.from_history(history[:1]).start == 1
    assert Turn.from_history(history[:3]).end == float("inf")

    def event(name, sid, category, phase, delta=""):
        return {"id": name, "type": f"session.{category}.{phase}", "created": 5,
                "data": {"sessionID": sid, "assistantMessageID": "a" if sid == "root" else "child-a",
                         "ordinal": 0, "delta": delta}}

    checkpoint = {"native": {"session_id": "root", "message_id": "u"}}
    tree = [{"id": sid, "location": {"directory": "/work"}} for sid in ("root", "child")]
    timelines = {"root": turn.messages, "child": []}
    live = [event("thinking", "root", "reasoning", "started"),
            event("thought", "root", "reasoning", "delta", "thought"),
            event("child-start", "child", "text", "started"), event("child-text", "child", "text", "delta", "child"),
            event("start", "root", "text", "started"), event("space", "root", "text", "delta", " "),
            event("visible", "root", "text", "delta", "answer")]
    inputs = (checkpoint, history, tree, timelines, live)
    before = copy.deepcopy(inputs)
    output, _ = project_observation("r", checkpoint, turn, tree, timelines, live, settled=False)
    assert inputs == before
    assert output.first_text_event_id == "visible:0"
    replay, _ = project_observation("r", output.checkpoint, turn, tree, timelines, live, settled=False)
    assert replay.events == [] and replay.first_text_event_id is None


async def test_resource_translation_preserves_private_defaults_and_applies_removals(opencode):
    driver = opencode.driver
    original = {
        "model": "private/model",
        "mcp": {"servers": {"private": {"type": "local", "command": ["private"]}}},
        "skills": ["private-skills"],
    }
    driver.options.config_file.write_text(json.dumps(original), encoding="utf-8")
    resources = Resources.model_validate(
        {
            "skills": [],
            "mcp_servers": {
                "remote": {"transport": "sse", "url": "https://mcp.test/events"},
                "local": {"transport": "stdio", "command": ["python", "server.py"]},
            },
        }
    )
    await driver.configure(resources)
    value = json.loads(driver.effective_config.read_text(encoding="utf-8"))
    assert value["model"] == "private/model" and value["skills"] == []
    assert value["mcp"]["servers"]["remote"] == {
        "type": "remote",
        "url": "https://mcp.test/events",
        "oauth": False,
    }
    assert value["mcp"]["servers"]["local"] == {"type": "local", "command": ["python", "server.py"]}
    before = driver.effective_config.stat().st_mtime_ns
    await driver.configure(resources)
    assert driver.effective_config.stat().st_mtime_ns == before
    await driver.configure(Resources())
    assert json.loads(driver.effective_config.read_text(encoding="utf-8")) == original
    assert json.loads(driver.options.config_file.read_text(encoding="utf-8")) == original


async def test_engine_start_binds_loopback_and_does_not_inherit_bucket_token(tmp_path, monkeypatch):
    config = bucket_config(tmp_path)
    config.permissions_file = tmp_path / "permissions.json"
    config.permissions_file.write_text("{}")
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "package.json").write_text('{"exports":{"./server":"index.mjs"}}')
    (plugin / "index.mjs").write_text("export default {}")
    config.adapter.driver_options = {"plugin_dir": str(plugin)}
    driver = OpenCodeDriver(config, "callback-only")
    process = SimpleNamespace(returncode=None)
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(driver, "ready", AsyncMock(return_value=True))
    monkeypatch.setattr(driver, "live", AsyncMock())
    monkeypatch.setenv("ADAPTER_TOKEN", "bucket-secret")
    try:
        await driver.start()
        args, kwargs = spawn.call_args
        assert args[1:] == ("serve", "--hostname", "127.0.0.1", "--port", "4097")
        env = kwargs["env"]
        assert "ADAPTER_TOKEN" not in env and env["ADAPTER_CALLBACK_TOKEN"] == "callback-only"
        assert env["OPENCODE_CONFIG_PROJECT_DISABLE"] == "true"
        assert env["OPENCODE_PASSWORD"] != "bucket-secret"
        assert json.loads(env["MANAGED_BUCKET"])["adapter_callback_url"] == "http://127.0.0.1:4096"
    finally:
        process.returncode = 0
        await driver.close()


@pytest.mark.parametrize("cause", ["permissions", "manifest", "unbuilt"])
async def test_startup_prerequisites_fail_before_spawning_engine(tmp_path, monkeypatch, cause):
    config = bucket_config(tmp_path)
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    if cause != "permissions":
        config.permissions_file = tmp_path / "permissions.json"
        config.permissions_file.write_text("{}")
    if cause == "unbuilt":
        (plugin / "package.json").write_text('{"exports":{"./server":"missing.mjs"}}')
    config.adapter.driver_options = {"plugin_dir": str(plugin)}
    driver = OpenCodeDriver(config, "callback")
    spawn = AsyncMock(side_effect=AssertionError("must fail before process creation"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    try:
        with pytest.raises(RuntimeError):
            await driver.start()
        spawn.assert_not_awaited()
    finally:
        await driver.close()


@pytest.mark.parametrize(
    "content_type,content,expected",
    [
        (
            "text/event-stream; charset=utf-8",
            ': ping\r\nid: 4\r\ndata: {"type":\r\ndata: "ok"}\r\n\r\n',
            [{"type": "ok"}],
        ),
        ("text/event-stream", 'data: {"one":1}\n\ndata: {"two":2}\n\n', [{"one": 1}, {"two": 2}]),
    ],
)
async def test_native_sse_parsing_preserves_multiline_frames(content_type, content, expected):
    response = httpx.Response(
        200,
        headers={"content-type": content_type},
        content=content,
        request=httpx.Request("GET", "http://native"),
    )
    assert [event async for event in sse(response)] == expected


@pytest.mark.parametrize(
    "content_type,content", [("application/json", "{}"), ("text/event-stream", "data: invalid\n\n")]
)
async def test_native_stream_rejects_wrong_transport_and_malformed_frames(content_type, content):
    response = httpx.Response(
        200,
        headers={"content-type": content_type},
        content=content,
        request=httpx.Request("GET", "http://native"),
    )
    with pytest.raises(ValueError):
        _ = [event async for event in sse(response)]
