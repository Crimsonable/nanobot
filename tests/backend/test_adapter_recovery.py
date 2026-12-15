"""Fault injection at admission, cancellation and SQLite commit boundaries."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest

from agent_adapter.drivers.base import Observation
from agent_adapter.service import AdapterService
from agent_backend.models import Result
from agent_backend.protocol import AgentEvent

pytestmark = pytest.mark.recovery


async def test_restart_delivers_committed_result_after_lost_ack(adapter):
    await adapter.enqueue(notify_control=True)
    adapter.service.finish(adapter.service.record("r"), Result(request_id="r", status="completed"))
    await adapter.service.close()
    report = AsyncMock(side_effect=[httpx.ReadTimeout("ack lost"), None])
    resumed = AdapterService(adapter.config, adapter.driver, report_result=report)
    adapter.service = resumed
    await resumed.start()
    await asyncio.wait_for(resumed.tasks["r"], timeout=4)
    assert report.await_count == 2 and report.await_args_list[0] == report.await_args_list[1]
    assert not resumed.db.records("pending_report")


def event(number):
    return AgentEvent(
        id=f"evt-{number}",
        type="message.part.delta",
        properties={
            "sessionID": "ses_contract",
            "messageID": "message",
            "partID": "part",
            "field": "text",
            "delta": "字",
        },
    )


async def test_snapshot_reads_legacy_title_until_a_session_event_exists(adapter):
    await adapter.enqueue()
    service = adapter.service
    service.db.put("request", "r", {**service.record("r"), "session_title": "旧标题"})
    sequence = service.last_sequence("r")
    assert service.snapshot("r")["session_title"] == "旧标题"
    assert service.last_sequence("r") == sequence
    service.append("r", "adapter.session", {"session_title": "新标题"})
    assert service.snapshot("r")["session_title"] == "新标题"


async def test_lost_admission_reply_retries_same_checkpoint_after_restart(adapter, monkeypatch):
    h = adapter
    await h.enqueue()
    original = h.driver.submit
    checkpoints = []

    async def uncertain(submit, checkpoint):
        assert h.service.record("r")["admission_attempted"] is True
        checkpoints.append(json.dumps(checkpoint, sort_keys=True))
        await original(submit, checkpoint)
        if len(checkpoints) == 1:
            raise httpx.ReadTimeout("reply lost after engine accepted input")

    monkeypatch.setattr(h.driver, "submit", uncertain)
    with pytest.raises(httpx.ReadTimeout):
        await h.service.poll("r")
    assert not h.service.record("r").get("admitted")
    await h.restart_adapter()
    await h.service.poll("r")
    assert len(checkpoints) == 2 and checkpoints[0] == checkpoints[1]
    assert len(h.driver.inputs) == 1
    assert h.service.record("r")["admitted"] is True


async def test_admitted_request_recovers_without_resubmission(adapter, monkeypatch):
    h = adapter
    await h.enqueue()
    await h.service.poll("r")
    h.answer()
    await h.restart_adapter()
    monkeypatch.setattr(
        h.driver, "submit", AsyncMock(side_effect=AssertionError("already admitted"))
    )
    assert await h.service.poll("r") is True
    assert h.service.snapshot("r")["result"]["content"] == "契约测试完成"


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("explicit_retry", [False, True])
async def test_cancel_intent_survives_driver_failure_and_restart(adapter, monkeypatch, expired, explicit_retry):
    h = adapter
    await h.enqueue()
    await h.service.poll("r")
    original = h.driver.cancel
    monkeypatch.setattr(h.driver, "cancel", AsyncMock(side_effect=httpx.ConnectError("offline")))
    with pytest.raises(httpx.ConnectError):
        await h.service.cancel("r", expired)
    assert h.service.record("r")["cancel_requested"] is True
    assert h.service.record("r")["cancel_expired"] is expired
    await h.restart_adapter()
    monkeypatch.setattr(h.driver, "cancel", original)
    h.answer(text="partial output")
    if explicit_retry:
        await h.service.cancel("r", expired=not expired)
    else:
        await h.service.poll("r")
    result = h.service.snapshot("r")["result"]
    assert result["status"] == ("failed" if expired else "cancelled")
    assert result["error"] == ("REQUEST_TIMEOUT" if expired else None)
    assert result["content"] == "partial output" and result["partial"]
    assert result["usage"]["output_tokens"] == 4
    assert len(h.driver.cancellations) == 1


@pytest.mark.parametrize("legacy_cancel", [False, True])
async def test_closed_before_admission_never_reaches_backend(adapter, monkeypatch, legacy_cancel):
    h = adapter
    await h.enqueue(deadline_at=1)
    if legacy_cancel:
        h.service.db.put("request", "r", {**h.service.record("r"), "cancel_requested": True})
    monkeypatch.setattr(h.driver, "submit", AsyncMock(side_effect=AssertionError("expired input")))
    monkeypatch.setattr(h.driver, "cancel", AsyncMock(side_effect=AssertionError("never admitted")))
    assert await h.service.poll("r") is True
    result = h.service.snapshot("r")["result"]
    assert result["status"] == ("cancelled" if legacy_cancel else "failed")
    assert result["error"] == (None if legacy_cancel else "REQUEST_TIMEOUT")


@pytest.mark.parametrize("failure_at", ["adapter.event", "adapter.result"])
async def test_checkpoint_dedupe_events_and_result_commit_atomically(
    adapter, monkeypatch, failure_at, caplog
):
    h = adapter
    await h.enqueue(notify_control=True)
    await h.service.poll("r")
    before = h.service.record("r")
    observation = Observation(
        checkpoint={**before["checkpoint"], "offset": 7},
        first_text_event_id="evt-1",
        events=[AgentEvent(id="session-title", type="session.updated",
            properties={"info": {"id": "ses_contract", "title": "Title"}}), event(1), event(2)],
        result=Result(request_id="r", status="completed", content="answer"),
    )
    h.driver.outputs["r"] = observation
    caplog.set_level("INFO", logger="request_timing")
    append = h.service.append

    def fail(rid, name, data):
        append(rid, name, data)
        if name == failure_at:
            raise OSError("simulated disk failure after write")

    with monkeypatch.context() as patch:
        patch.setattr(h.service, "append", fail)
        with pytest.raises(OSError):
            await h.service.poll("r")
    assert h.service.record("r") == before
    assert not h.service.db.records("pending_report")
    assert h.service.events("r", 0) == []
    assert "first_text_committed" not in caplog.text and "adapter_terminal" not in caplog.text
    await h.restart_adapter()
    writes = Mock(wraps=h.service.db.put)
    monkeypatch.setattr(h.service.db, "put", writes)
    assert await h.service.poll("r") is True
    frames = h.service.events("r", 0)
    assert [f["event"] for f in frames] == [
        "adapter.event",
        "adapter.session",
        "adapter.event",
        "adapter.event",
        "adapter.result",
    ]
    assert [f["sequence"] for f in frames] == [1, 2, 3, 4, 5]
    assert writes.call_args_list == [
        call("pending_report", "r", {"request_id": "r", "status": "completed", "error": None}),
        call("request", "r", h.service.record("r")),
    ]
    assert h.service.snapshot("r")["result"] == frames[-1]["data"]
    assert h.service.record("r")["first_text_sequence"] == 3
    assert caplog.text.count("first_text_committed") == caplog.text.count("adapter_terminal") == 1


@pytest.mark.parametrize("driver_method", ["submit", "observe"])
async def test_late_driver_reply_cannot_replace_a_terminal_commit(adapter, monkeypatch, driver_method):
    h = adapter
    await h.enqueue()
    checkpoint = h.service.record("r")["checkpoint"]

    async def late_observation(submit, _):
        h.service.finish(h.service.record("r"), Result(request_id="r", status="cancelled"))
        return Observation(checkpoint={**checkpoint, "late": True}, events=[event(1)],
                           result=Result(request_id="r", status="completed", content="late"))

    monkeypatch.setattr(h.driver, driver_method, late_observation)
    assert await h.service.poll("r")
    row = h.service.record("r")
    assert row["status"] == row["result"]["status"] == "cancelled"
    assert row["checkpoint"] == checkpoint
    assert [frame["event"] for frame in h.service.events("r", 0)] == ["adapter.result"]


async def test_repeated_observations_dedupe_per_request_and_resume_after_restart(adapter):
    h = adapter
    for rid in ("r", "other"):
        await h.enqueue(rid)
        await h.service.poll(rid)
        h.driver.outputs[rid] = Observation(
            checkpoint=h.service.record(rid)["checkpoint"], events=[event(1), event(1)]
        )
        await h.service.poll(rid)
        await h.service.poll(rid)
    await h.restart_adapter()
    for rid in ("r", "other"):
        await h.service.poll(rid)
        assert [f["data"]["id"] for f in h.service.events(rid, 0)] == ["evt-1"]


async def test_status_distinguishes_pending_admission_from_native_work_after_restart(adapter, monkeypatch):
    await adapter.enqueue("queued")
    await adapter.enqueue("running", sid="another")
    await adapter.service.poll("running")
    adapter.set_busy(False)
    await adapter.restart_adapter()
    service = adapter.service
    monkeypatch.setattr(service.db, "pending_requests", Mock(side_effect=AssertionError("full scan")))
    status = await service.status()
    assert status["busy"] and status["pending_requests"] == 2
    assert service.session_pending("ses_contract") and service.session_pending("another")
    await service.cancel("queued")
    status = await service.status()
    assert not status["busy"] and status["pending_requests"] == 1
    assert not service.session_pending("ses_contract") and service.session_pending("another")


async def test_event_pages_are_bounded_ordered_and_lossless(adapter, monkeypatch):
    h = adapter
    await h.enqueue()
    h.driver.outputs["r"] = Observation(
        checkpoint=h.service.record("r")["checkpoint"], events=[event(i) for i in range(600)]
    )
    await h.service.poll("r")
    pages = [await h.events("r", cursor) for cursor in (0, 256, 512, 600)]
    assert [len(p["events"]) for p in pages] == [256, 256, 88, 0]
    assert all(p["last_sequence"] == 600 for p in pages)
    assert [f["sequence"] for p in pages for f in p["events"]] == list(range(1, 601))
    h.service.finish(h.service.record("r"), Result(request_id="r", status="completed", content="第一行\r\n第二行"))
    monkeypatch.setattr(h.service, "record", Mock(side_effect=AssertionError("loaded checkpoint on replay")))
    replay = await h.http.get("/v1/requests/r/events/stream?after=255")
    frames = [f for page in pages for f in page["events"] if f["sequence"] > 255]
    frames.extend((await h.events("r", 600))["events"])
    assert replay.text == "".join(
        f"id: {f['sequence']}\nevent: {f['event']}\ndata: {json.dumps(f['data'], ensure_ascii=False)}\n\n"
        for f in frames)


async def test_terminal_write_wakes_waiting_and_slow_subscribers(adapter):
    await adapter.enqueue()
    service = adapter.service
    service.append("r", "adapter.event", event(1).model_dump(mode="json"))

    async def remaining(stream):
        return [frame async for frame in stream]

    slow = service.stream_events("r", 0, initial=False)
    async with asyncio.timeout(3):
        assert (await anext(slow)).startswith("id: 1\n")
        current = asyncio.create_task(remaining(service.stream_events("r", 1, initial=False)))
        ahead = asyncio.create_task(remaining(service.stream_events("r", 99, initial=False)))
        await asyncio.sleep(0)
        service.finish(service.record("r"), Result(request_id="r", status="completed", content="done"))
        active_tail, ahead_tail, slow_tail = await asyncio.gather(current, ahead, remaining(slow))
    assert active_tail == slow_tail and len(active_tail) == 1
    assert active_tail[0].startswith("id: 2\nevent: adapter.result\n")
    assert ahead_tail == []


async def test_idle_heartbeat_does_not_advance_replay_cursor(adapter, monkeypatch):
    await adapter.enqueue()
    monkeypatch.setattr("agent_adapter.service.HEARTBEAT_SECONDS", 0.01)
    stream = adapter.service.stream_events("r", 0, initial=False)
    reads = Mock(wraps=adapter.service._replay_page)
    monkeypatch.setattr(adapter.service, "_replay_page", reads)
    async with asyncio.timeout(3):
        assert await anext(stream) == ": ping\n\n"
        assert await anext(stream) == ": ping\n\n"
        assert reads.call_count == 1
        await adapter.cancel("r")
        assert (await anext(stream)).startswith("id: 1\nevent: adapter.result\n")
        assert await anext(stream, None) is None


async def test_worker_sleeps_until_its_session_changes(adapter):
    await adapter.enqueue()
    service, driver = adapter.service, adapter.driver
    observed = asyncio.Event()
    observe = driver.observe

    async def observe_turn(*args):
        observed.set()
        return await observe(*args)

    driver.observe = AsyncMock(side_effect=observe_turn)
    worker = asyncio.create_task(service.run("r"))
    try:
        await asyncio.wait_for(observed.wait(), 2)
        driver.changes.notify("unrelated")
        await asyncio.sleep(0.6)
        assert driver.observe.await_count == 1
        adapter.answer()
        driver.changes.notify("ses_contract")
        await asyncio.wait_for(worker, 2)
        assert service.snapshot("r")["result"]["status"] == "completed"
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_concurrent_poll_and_cancel_produce_one_terminal_event(adapter):
    h = adapter
    await h.enqueue()
    await h.service.poll("r")
    h.answer()
    await asyncio.gather(h.service.poll("r"), h.service.cancel("r"), h.service.poll("r"))
    frames = h.service.events("r", 0)
    assert sum(f["event"] == "adapter.result" for f in frames) == 1
    assert frames[-1]["data"] == h.service.snapshot("r")["result"]


async def test_start_resumes_only_pending_workers_and_close_releases_writer(adapter, monkeypatch):
    h = adapter
    await h.enqueue("done")
    await h.service.cancel("done")
    h.service.report_result = AsyncMock()
    await h.service.run("done")
    await h.enqueue("pending")
    watched = []
    monkeypatch.setattr(h.service, "watch", watched.append)
    await h.service.start()
    assert watched == ["pending"]
    assert h.driver.calls[:2] == ["configure", "start"]
    task = h.service.resource_task
    await h.service.close()
    assert task.done() and h.driver.calls[-1] == "close"
    h.service = AdapterService(h.config, h.driver)  # Writer lock has been released.


async def test_worker_retries_transient_error_without_losing_request(adapter, monkeypatch):
    h = adapter
    await h.enqueue()
    original = h.driver.observe
    observed = asyncio.Event()
    calls = 0

    async def flaky(submit, checkpoint):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("temporarily unavailable")
        h.answer()
        observed.set()
        return await original(submit, checkpoint)

    monkeypatch.setattr(h.driver, "observe", flaky)
    h.service.report_result = AsyncMock()
    h.service.watch = AdapterService.watch.__get__(h.service)
    h.service.watch("r")
    task = h.service.tasks["r"]
    h.service.watch("r")
    assert h.service.tasks["r"] is task
    await asyncio.wait_for(task, 3)
    assert observed.is_set() and calls == 2
    assert h.service.snapshot("r")["status"] == "completed"
