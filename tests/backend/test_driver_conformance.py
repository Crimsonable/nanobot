"""Same assertions for every registered test harness; no engine-specific branches."""

import asyncio
import json

import httpx
import pytest

from agent_backend.protocol import EventFrame, RequestSnapshot, SessionArchive, SessionInfo

pytestmark = pytest.mark.conformance


async def test_health_and_required_capabilities(driver_harness):
    h = driver_harness
    assert await h.ready() is True
    caps = await h.capabilities()
    assert caps["protocol_version"] == "1.0" and caps["event_profile"] == "opencode-v1"
    for key in ("sessions", "requests", "cancel", "snapshots", "events", "recovery"):
        assert caps[key] is True, key
    assert caps["archive_formats"]


async def test_session_identity_and_idempotent_ensure(driver_harness):
    h = driver_harness
    spec = h.spec()
    first = await h.create_session("s", spec.workspace, spec.owner)
    assert await h.create_session("s", spec.workspace, spec.owner) == first
    assert SessionInfo.model_validate(await h.session("s")).owner == spec.owner


async def test_submit_is_durable_and_idempotent_under_concurrency(driver_harness):
    h = driver_harness
    value = await h.enqueue()
    results = await asyncio.gather(*(h.submit(value) for _ in range(12)))
    assert all(r["status"] == "queued" for r in results)
    assert len(h.service.db.records("request")) == 1
    await h.service.poll("r")
    assert (await h.request("r"))["status"] == "accepted"
    h.answer()
    await h.service.poll("r")
    assert (await h.submit(value))["status"] == "completed"


@pytest.mark.parametrize(
    "patch",
    [{"content": "changed"}, {"chat_id": "other"}, {"metadata": {"new": True}}, {"deadline_at": 1}],
)
async def test_request_id_cannot_change_input(driver_harness, patch):
    h = driver_harness
    value = await h.enqueue()
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await h.submit({**value, **patch})
    assert exc.value.response.status_code == 409
    assert exc.value.response.json()["error"]["code"] == "REQUEST_CONFLICT"


async def test_complete_result_usage_events_and_terminal_immutability(
    driver_harness, event_validator
):
    h = driver_harness
    await h.enqueue()
    await h.service.poll("r")
    h.answer()
    assert await h.service.poll("r") is True
    result = RequestSnapshot.model_validate(await h.request("r"))
    assert result.status == "completed" and result.result.content == "契约测试完成"
    assert result.result.usage.input_tokens == 12 and result.result.usage.output_tokens == 4
    assert result.session_title == "Contract title"
    first = await h.events("r")
    frames = [EventFrame.model_validate(e) for e in first["events"]]
    assert [f.sequence for f in frames] == list(range(1, len(frames) + 1))
    assert frames[-1].event == "adapter.result"
    assert sum(f.event == "adapter.result" for f in frames) == 1
    assert frames[-1].data == result.result
    for frame in frames:
        if frame.event == "adapter.event":
            event_validator.validate(frame.data.model_dump(mode="json"))
    await h.cancel("r")
    await h.service.poll("r")
    assert await h.events("r") == first
    assert await h.request("r") == result.model_dump(mode="json")


async def test_partial_step_is_not_request_completion(driver_harness):
    h = driver_harness
    await h.enqueue()
    await h.service.poll("r")
    h.answer(idle=False)
    assert await h.service.poll("r") is False
    assert (await h.request("r"))["result"] is None
    assert (await h.status())["busy"] is True


@pytest.mark.parametrize("admitted", [False, True])
@pytest.mark.parametrize("expired", [False, True])
async def test_cancel_and_deadline_leave_next_request_runnable(driver_harness, admitted, expired):
    h = driver_harness
    await h.enqueue()
    if admitted:
        await h.service.poll("r")
    result = await h.cancel("r", expired=expired)
    assert result["status"] == ("failed" if expired else "cancelled")
    assert result["result"]["error"] == ("REQUEST_TIMEOUT" if expired else None)
    await h.enqueue("next")
    await h.service.poll("next")
    h.answer("next")
    await h.service.poll("next")
    assert (await h.request("next"))["status"] == "completed"


async def test_backend_internal_work_keeps_bucket_busy(driver_harness):
    h = driver_harness
    h.set_busy(True)
    assert (await h.status())["busy"] is True
    assert (await h.status())["pending_requests"] == 0
    h.set_busy(False)
    assert (await h.status())["busy"] is False


async def test_sse_exact_replay_and_last_event_id_precedence(driver_harness):
    h = driver_harness
    await h.enqueue()
    await h.service.poll("r")
    h.answer()
    await h.service.poll("r")
    events = (await h.events("r"))["events"]
    response = await h.http.get(
        "/v1/requests/r/events/stream?after=0", headers={"Last-Event-ID": "1"}
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    expected = "".join(
        f"id: {e['sequence']}\nevent: {e['event']}\ndata: "
        + json.dumps(e["data"], ensure_ascii=False)
        + "\n\n"
        for e in events[1:]
    )
    assert response.text == expected
    response = await h.http.get(
        "/v1/requests/r/events/stream", headers={"Last-Event-ID": str(len(events))}
    )
    assert response.text == ""


async def test_adapter_restart_preserves_result_events_and_idempotency(driver_harness):
    h = driver_harness
    value = await h.enqueue()
    await h.service.poll("r")
    h.answer()
    await h.service.poll("r")
    snapshot, events = await h.request("r"), await h.events("r")
    await h.restart_adapter()
    assert await h.request("r") == snapshot
    assert await h.events("r") == events
    assert await h.submit(value) == snapshot
    assert await h.service.poll("r") is True
    assert await h.events("r") == events


async def test_archive_roundtrip_verify_and_idempotent_delete(driver_harness, harness_factory):
    source = driver_harness
    target = harness_factory("target", source.kind)
    try:
        await source.enqueue()
        await source.service.poll("r")
        source.answer()
        await source.service.poll("r")
        archive = await source.export_session("ses_contract")
        parsed = SessionArchive.model_validate(archive)
        assert parsed.format in (await target.capabilities())["archive_formats"]
        workspace = target.spec().workspace
        for _ in range(2):
            assert (await target.import_session(archive, workspace))["verified"] is True
            assert (await target.verify_session(archive, workspace))["verified"] is True
        assert (await target.session("ses_contract"))["title"] == "Contract title"
        for _ in range(2):
            assert (await source.delete_session(archive, source.spec().workspace))[
                "verified"
            ] is True
        assert (await source.http.get("/v1/sessions/ses_contract")).status_code == 404
        assert (await target.verify_session(archive, workspace))["verified"] is True
    finally:
        await target.close()


async def test_archive_rejects_foreign_format_and_pending_session(driver_harness):
    h = driver_harness
    spec = h.spec()
    await h.create_session("ses_contract", spec.workspace, spec.owner)
    archive = await h.export_session("ses_contract")
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await h.import_session({**archive, "format": "foreign-engine"}, spec.workspace)
    assert exc.value.response.json()["error"]["code"] == "ARCHIVE_INCOMPATIBLE"
    await h.enqueue()
    for operation in (
        h.export_session("ses_contract"),
        h.import_session(archive, spec.workspace),
        h.verify_session(archive, spec.workspace),
        h.delete_session(archive, spec.workspace),
    ):
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await operation
        assert exc.value.response.json()["error"]["code"] == "SESSION_BUSY"
