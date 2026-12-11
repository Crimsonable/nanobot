import asyncio
import copy
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from adapter_harness import Harness, bucket_config

from agent_adapter.drivers.base import Observation
from agent_adapter.drivers.opencode.client import OpenCode
from agent_backend.models import Result


@pytest_asyncio.fixture
async def engine(tmp_path):
    h = Harness(bucket_config(tmp_path), "opencode")
    try:
        yield h
    finally:
        await h.close()


async def test_admission_is_protected_but_stale_request_is_not_native_work(engine):
    h = engine
    await h.enqueue(deadline_at=None)
    assert (await h.status())["busy"]
    await h.service.poll("r")
    assert (await h.status())["busy"]
    h.native.working.clear()  # Engine stopped; the durable request has not reached a terminal state.
    status = await h.status()
    assert status["pending_requests"] == 1 and not status["busy"]
    h.native.inboxes["ses_contract"] = [{"id": "other-input"}]
    assert (await h.status())["busy"]


@pytest.mark.parametrize("history_kind", ["user-only", "missing", "completed", "unfinished-tool"])
async def test_stable_native_inactivity_closes_missing_end_marker(engine, monkeypatch, history_kind):
    h = engine
    now = [100.0]
    monkeypatch.setattr("agent_adapter.drivers.opencode.driver.time.time", lambda: now[0])
    await h.enqueue(deadline_at=None)
    await h.service.poll("r")
    if history_kind in {"completed", "unfinished-tool"}:
        h.answer(idle=False)
        if history_kind == "unfinished-tool":
            h.native.history["ses_contract"][-1]["finish"] = "tool-calls"
    elif history_kind == "missing":
        h.native.history["ses_contract"].clear()
    h.native.working.clear()
    assert not await h.service.poll("r")
    now[0] += 4
    assert not await h.service.poll("r")
    await h.restart_adapter()
    now[0] += 2
    assert await h.service.poll("r")
    result = h.service.snapshot("r")["result"]
    assert result["status"] == ("completed" if history_kind == "completed" else "failed")
    assert result["error"] == ({"missing": "NATIVE_INPUT_MISSING", "completed": None}.get(
        history_kind, "NATIVE_EXECUTION_INTERRUPTED"))
    assert h.service.events("r", 0)[-1]["event"] == "adapter.result"


async def test_native_activity_resets_inactive_grace(engine, monkeypatch):
    h = engine
    now = [100.0]
    monkeypatch.setattr("agent_adapter.drivers.opencode.driver.time.time", lambda: now[0])
    await h.enqueue(deadline_at=None)
    await h.service.poll("r")
    h.native.working.clear()
    await h.service.poll("r")
    now[0] += 10
    h.native.active = True
    assert not await h.service.poll("r")
    assert "inactive" not in h.service.record("r")["checkpoint"]
    h.native.active = False
    assert not await h.service.poll("r")


async def test_aborted_step_closes_even_with_later_input_parked(engine):
    h = engine
    await h.enqueue(deadline_at=None)
    await h.service.poll("r")
    h.answer(idle=False)
    last = h.native.history["ses_contract"][-1]
    last.update(finish="error", error={"type": "aborted", "message": "Step interrupted"})
    h.native.working.clear()
    h.native.inboxes["ses_contract"] = [{"id": "later-input"}]
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["status"] == "cancelled"
    assert (await h.status())["busy"]  # Inbox work still owns the instance.


async def test_child_inbox_delays_root_completion(engine):
    h = engine
    await h.enqueue(deadline_at=None)
    await h.service.poll("r")
    h.answer()
    child = {**copy.deepcopy(h.native.sessions["ses_contract"]), "id": "ses_child", "parentID": "ses_contract"}
    h.native.sessions["ses_child"] = child
    h.native.history["ses_child"] = []
    h.native.inboxes["ses_child"] = [{"id": "child-work"}]
    assert not await h.service.poll("r")
    h.native.inboxes["ses_child"] = []
    assert await h.service.poll("r")


async def test_queued_input_is_neither_failed_nor_resubmitted(engine, monkeypatch):
    h = engine
    await h.enqueue(deadline_at=None)
    await h.service.poll("r")
    mid = h.service.record("r")["checkpoint"]["native"]["message_id"]
    h.native.history["ses_contract"].clear()
    h.native.working.clear()
    h.native.inboxes["ses_contract"] = [{"id": mid}]
    await h.restart_adapter()
    monkeypatch.setattr(h.driver, "submit", AsyncMock(side_effect=AssertionError("duplicate admission")))
    assert not await h.service.poll("r")
    assert "inactive" not in h.service.record("r")["checkpoint"]
    assert (await h.status())["busy"]


async def test_parked_head_wakes_once_after_stable_idle_across_restart(engine, monkeypatch):
    h = engine
    now = [100.0]
    monkeypatch.setattr("agent_adapter.drivers.opencode.driver.time.time", lambda: now[0])
    await h.enqueue(deadline_at=None)
    sid = "ses_contract"
    mid = h.service.record("r")["checkpoint"]["native"]["message_id"]
    head = {"id": mid, "type": "user", "delivery": "queue",
            "payload": {"metadata": {"managed": {"request_id": "r"}}}}
    h.native.inboxes[sid] = [head, {"id": "later"}]
    h.native.submit = AsyncMock()
    h.native.wake_input = AsyncMock()
    h.native.http.get = AsyncMock(side_effect=AssertionError("queued inputs have no history"))
    assert not await h.service.poll("r")
    await h.restart_adapter()
    now[0] += 10
    assert not await h.service.poll("r")
    h.native.wake_input.assert_not_awaited()
    now[0] += 10
    assert not await h.service.poll("r")
    now[0] += 20
    assert not await h.service.poll("r")
    h.native.wake_input.assert_awaited_once_with(sid, mid)
    h.native.submit.assert_awaited_once()
    assert h.service.events("r", 0) == []


@pytest.mark.parametrize("blocked", ["earlier", "foreign", "running", "job", "child", "race"])
async def test_parked_input_never_preempts_work_or_skips_the_head(engine, monkeypatch, blocked):
    h = engine
    await h.enqueue(deadline_at=None)
    sid = "ses_contract"
    mid = h.service.record("r")["checkpoint"]["native"]["message_id"]
    item = {"id": mid, "type": "user", "delivery": "queue",
            "payload": {"metadata": {"managed": {"request_id": "foreign" if blocked == "foreign" else "r"}}}}
    h.native.inboxes[sid] = [item]
    h.native.submit = AsyncMock()
    h.native.wake_input = AsyncMock()
    monkeypatch.setattr("agent_adapter.drivers.opencode.driver.QUEUE_GRACE_SECONDS", 0)
    if blocked == "earlier":
        h.native.inboxes[sid].insert(0, {"id": "earlier"})
    elif blocked == "running":
        h.native.working.add(sid)
    elif blocked == "job":
        h.native.jobs = [{"id": "shell"}]
    elif blocked == "child":
        h.native.sessions["child"] = {"id": "child", "parentID": sid}
        h.native.inboxes["child"] = [{"id": "pending"}]
    elif blocked == "race":
        h.native.inbox = AsyncMock(side_effect=[[item], []])
    assert not await h.service.poll("r")
    h.native.wake_input.assert_not_awaited()


async def test_expired_parked_head_is_cancelled_before_wakeup(engine, monkeypatch):
    h = engine
    now = [100.0]
    monkeypatch.setattr("agent_adapter.drivers.opencode.driver.time.time", lambda: now[0])
    await h.enqueue(deadline_at=110)
    mid = h.service.record("r")["checkpoint"]["native"]["message_id"]
    h.native.inboxes["ses_contract"] = [{"id": mid, "type": "user", "delivery": "queue",
                                         "payload": {"metadata": {"managed": {"request_id": "r"}}}}]
    h.native.submit = AsyncMock()
    h.native.wake_input = AsyncMock()
    assert not await h.service.poll("r")
    now[0] += 20
    assert await h.service.poll("r")
    assert h.service.record("r")["result"]["error"] == "REQUEST_TIMEOUT"
    assert not await h.native.inbox("ses_contract")
    h.native.wake_input.assert_not_awaited()


async def test_recovery_compacts_old_tool_state_without_changing_published_frames(engine):
    h = engine
    await h.enqueue()
    await h.service.poll("r")
    row = h.service.record("r")
    projection = row["checkpoint"]["projections"]["ses_contract"]
    args = {"filename": "archive", "content_base64": "A" * 1_000_000}
    projection.setdefault("parts", {})["legacy"] = {
        "type": "tool", "state": {"metadata": {"toolCalls": [{"input": args}]}}}
    h.service.db.put("request", "r", row)
    frames = h.service.events("r", 0)
    await h.restart_adapter()
    assert not await h.service.poll("r")
    updated = h.service.record("r")["checkpoint"]["projections"]["ses_contract"]
    assert updated["parts"]["legacy"]["state"]["metadata"]["toolCalls"] == [
        {"input": {"filename": "archive"}}]
    assert h.service.events("r", 0) == frames


async def test_periodic_reconcile_recovers_without_native_notification(engine, monkeypatch):
    h = engine
    await h.enqueue(deadline_at=None)
    await h.service.poll("r")
    checkpoint = copy.deepcopy(h.service.record("r")["checkpoint"])
    observe = AsyncMock(side_effect=[Observation(checkpoint),
        Observation(checkpoint, result=Result(request_id="r", status="failed", error="interrupted"))])
    monkeypatch.setattr(h.driver, "observe", observe)
    monkeypatch.setattr("agent_adapter.service.RECONCILE_SECONDS", .01)
    await asyncio.wait_for(h.service.run("r"), 1)
    assert observe.await_count == 2
    assert h.service.snapshot("r")["result"]["error"] == "interrupted"


@pytest.mark.parametrize("reason", ["later-page-inbox", "active-after-consumption", "background", "idle"])
async def test_native_busy_reads_all_sessions_and_rechecks_consumption_race(reason):
    active_reads = 0
    inbox_reads = []

    def respond(request):
        nonlocal active_reads
        path = request.url.path
        if path == "/api/session/active":
            active_reads += 1
            data = {"child": {"type": "running"}} if reason == "active-after-consumption" and active_reads > 1 else {}
        elif path == "/api/experimental/job":
            data = [{"id": "background"}] if reason == "background" else []
        elif path == "/api/session":
            later = request.url.params.get("cursor") == "next"
            return httpx.Response(200, json={"data": [{"id": "child" if later else "root"}],
                "cursor": {} if later else {"next": "next"}})
        else:
            assert path.endswith("/inbox")
            inbox_reads.append(path)
            data = [{"id": "queued"}] if reason == "later-page-inbox" and "/child/" in path else []
        return httpx.Response(200, json={"data": data})

    native = OpenCode({"url": "http://native", "password": "test"})
    await native.http.aclose()
    native.http = httpx.AsyncClient(base_url="http://native", transport=httpx.MockTransport(respond))
    try:
        assert await native.busy() is (reason != "idle")
        if reason != "background":
            assert inbox_reads == ["/api/session/root/inbox", "/api/session/child/inbox"]
    finally:
        await native.close()
