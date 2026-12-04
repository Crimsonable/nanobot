"""Fault injection at admission, cancellation and SQLite commit boundaries."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_adapter.drivers.base import Observation
from agent_adapter.service import AdapterService
from agent_backend.models import Result
from agent_backend.protocol import AgentEvent

pytestmark = pytest.mark.recovery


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
async def test_cancel_intent_survives_driver_failure_and_restart(adapter, monkeypatch, expired):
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
    await h.service.poll("r")
    result = h.service.snapshot("r")["result"]
    assert result["status"] == ("failed" if expired else "cancelled")
    assert len(h.driver.cancellations) == 1


async def test_expired_before_admission_never_reaches_backend(adapter, monkeypatch):
    h = adapter
    await h.enqueue(deadline_at=1)
    monkeypatch.setattr(h.driver, "submit", AsyncMock(side_effect=AssertionError("expired input")))
    monkeypatch.setattr(h.driver, "cancel", AsyncMock(side_effect=AssertionError("never admitted")))
    assert await h.service.poll("r") is True
    assert h.service.snapshot("r")["result"]["error"] == "REQUEST_TIMEOUT"


@pytest.mark.parametrize("failure_at", ["adapter.event", "adapter.result"])
async def test_checkpoint_dedupe_events_and_result_commit_atomically(
    adapter, monkeypatch, failure_at
):
    h = adapter
    await h.enqueue()
    await h.service.poll("r")
    before = h.service.record("r")
    observation = Observation(
        checkpoint={**before["checkpoint"], "offset": 7},
        events=[AgentEvent(id="session-title", type="session.updated",
            properties={"info": {"id": "ses_contract", "title": "Title"}}), event(1), event(2)],
        result=Result(request_id="r", status="completed", content="answer"),
    )
    h.driver.outputs["r"] = observation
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
    assert h.service.events("r", 0) == []
    await h.restart_adapter()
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


async def test_event_pages_are_bounded_ordered_and_lossless(adapter):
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
    h.service.watch = AdapterService.watch.__get__(h.service)
    h.service.watch("r")
    task = h.service.tasks["r"]
    h.service.watch("r")
    assert h.service.tasks["r"] is task
    await asyncio.wait_for(task, 3)
    assert observed.is_set() and calls == 2
    assert h.service.snapshot("r")["status"] == "completed"
