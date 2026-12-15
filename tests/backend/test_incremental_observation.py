"""Compare the native SSE fast path with a full history reconciliation."""
import copy
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from adapter_harness import Harness, bucket_config

from agent_adapter.drivers.opencode.transport import NativeEvents
from agent_backend.models import Submit

pytestmark = pytest.mark.driver
ROOT = "ses_contract"


def event(eid, text=None, *, sid=ROOT, category="text", mid=None):
    data = {"sessionID": sid, "assistantMessageID": mid or "a-" + sid, "ordinal": 0}
    if text is not None:
        data["delta"] = text
    phase = "started" if text is None else "delta"
    return {"id": eid, "type": f"session.{category}.{phase}", "created": 1150, "data": data}


@pytest_asyncio.fixture
async def streaming(tmp_path):
    h = Harness(bucket_config(tmp_path), "opencode")
    try:
        await h.enqueue()
        await h.service.poll("r")
        native = h.native
        native.sessions["child"] = {**native.sessions[ROOT], "id": "child", "parentID": ROOT}
        for sid in (ROOT, "child"):
            native.history.setdefault(sid, []).append({
                "type": "assistant", "id": "a-" + sid, "content": [], "agent": "build",
                "model": {"providerID": "p", "id": "m"}, "time": {"created": 1100},
            })
            h.driver.events.append(event("start-" + sid, sid=sid))
        h.driver.events.append(event("think", category="reasoning"))
        await h.service.poll("r")
        native.http.get = AsyncMock(wraps=native.http.get)
        native.tree = AsyncMock(wraps=native.tree)
        native.idle = AsyncMock(wraps=native.idle)
        yield h
    finally:
        await h.close()


async def test_deltas_match_snapshot_without_history_tree_or_idle_requests(streaming):
    h = streaming
    row = h.service.record("r")
    submit = Submit.model_validate(row["submit"])
    checkpoint = row["checkpoint"]
    original = copy.deepcopy(checkpoint)
    h.driver.events.extend([
        event("other", "not ours", sid="unrelated"), event("child", "child", sid="child"),
        event("reason", "thought", category="reasoning"), event("space", " "),
        event("first", "你"), event("first", "你"), event("second", "好"),
    ])
    fast = await h.driver.observe(submit, checkpoint)
    assert checkpoint == original
    assert fast.first_text_event_id == "first:0" and fast.result is None
    assert [f.properties["delta"] for f in fast.events] == ["child", "thought", " ", "你", "好"]
    for call in (h.native.http.get, h.native.tree, h.native.idle):
        call.assert_not_awaited()

    full = await h.driver.observe(submit, {k: v for k, v in checkpoint.items() if k != "stream"})
    assert full.events == fast.events and full.first_text_event_id == fast.first_text_event_id
    assert full.checkpoint["projections"] == fast.checkpoint["projections"]
    assert full.checkpoint["seen"] == fast.checkpoint["seen"]


async def test_failed_delta_commit_retries_same_cursor_then_settles_once(streaming, monkeypatch):
    h = streaming
    original = h.service.record("r")
    h.driver.events.append(event("live", "answer"))
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("commit failed")

        patch.setattr(h.service.db, "put", fail)
        with pytest.raises(OSError, match="commit failed"):
            await h.service.poll("r")
    assert h.service.record("r") == original
    assert not await h.service.poll("r")
    h.native.http.get.assert_not_awaited()
    h.native.history[ROOT].pop()
    h.answer(text="authoritative final")
    h.driver.events.append({"id": "end", "type": "session.execution.succeeded",
                            "created": 1300, "data": {"sessionID": ROOT}})
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["content"] == "authoritative final"
    frames = h.service.events("r", 0)
    assert sum(f["data"].get("id") == "live:0" for f in frames) == 1
    assert frames[-1]["event"] == "adapter.result"


@pytest.mark.parametrize("cause", ["restart", "gap", "overflow", "elapsed", "idle", "unknown",
                                   "child", "question", "cancel"])
async def test_uncertain_stream_always_reconciles(streaming, cause):
    h = streaming
    row = h.service.record("r")
    checkpoint = row["checkpoint"]
    if cause == "restart":
        h.driver.events = NativeEvents()
    elif cause == "gap":
        h.driver.events.invalidate()
    elif cause == "overflow":
        for i in range(4097):
            h.driver.events.append(event(str(i), "other", sid="other"))
    elif cause == "elapsed":
        checkpoint["stream"]["checked"] -= 10
    elif cause == "unknown":
        h.driver.events.append(event("other-message", "wrong turn", mid="successor"))
    elif cause == "child":
        h.driver.events.append({"id": "created", "type": "session.created", "created": 1150,
                                "data": {"sessionID": "new", "parentID": ROOT}})
    elif cause == "question":
        h.driver.events.append({"id": "form", "type": "form.created", "created": 1150,
                                "data": {"sessionID": ROOT, "form": {}}})
    elif cause == "cancel":
        await h.driver.cancel(checkpoint)
    if cause != "idle":
        h.driver.events.append(event("last", "text"))
    result = await h.driver.observe(Submit.model_validate(row["submit"]), checkpoint)
    h.native.http.get.assert_awaited()
    h.native.tree.assert_awaited()
    assert not any(f.properties.get("delta") == "wrong turn" for f in result.events)
