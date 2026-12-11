"""OpenCode form ownership, user-message priority and timeout behaviour."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from adapter_harness import Harness, bucket_config

from agent_adapter.drivers.opencode.client import OpenCode
from agent_adapter.drivers.opencode.driver import QUESTION_TIMEOUT_MESSAGE

SID = "ses_contract"


def user(rid, deadline=None):
    return {"type": "user", "id": "msg_" + rid, "delivery": "queue",
            "payload": {"metadata": {"managed": {"request_id": rid, "deadline_at": deadline}}}}


@pytest_asyncio.fixture
async def waiting(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("agent_adapter.drivers.opencode.driver.time.time", lambda: now[0])
    h = Harness(bucket_config(tmp_path), "opencode")
    try:
        await h.enqueue(deadline_at=None)
        await h.service.poll("r")
        h.native.history[SID].append({
            "type": "assistant", "id": "a", "agent": "build", "model": {"providerID": "p", "id": "m"},
            "time": {"created": 2000},
            "content": [{"type": "tool", "id": "call", "name": "question",
                         "time": {"created": 99000, "ran": 100000}, "state": {"status": "running"}}],
        })
        form = {"sessionID": SID, "id": "frm_one",
                "metadata": {"kind": "question", "tool": {"messageID": "a", "id": "call"}}}
        h.native.forms = AsyncMock(return_value=[form])
        h.native.dismiss_question = AsyncMock(return_value=True)
        yield h, now
    finally:
        await h.close()


@pytest.mark.parametrize("seconds", [0, 59.999, 60, 300])
async def test_queued_user_wins_even_when_timeout_is_due(waiting, seconds):
    h, now = waiting
    now[0] += seconds
    h.native.inboxes[SID] = [user("next")]
    assert not await h.service.poll("r")
    h.native.dismiss_question.assert_awaited_once_with(SID, "frm_one", message=None)
    assert h.native.inboxes[SID] == [user("next")]
    assert len(h.native.submissions) == 1
    assert h.service.snapshot("r")["result"] is None  # Wait for actual native settlement.


async def test_wait_runs_from_native_tool_start_across_observer_restart(waiting):
    h, now = waiting
    h.native.inboxes["other"] = [user("unrelated")]
    h.native.inboxes[SID] = [user("r"), user("expired", 101), {"type": "synthetic"}, {"type": "user"}]
    now[0] = 159.99
    assert not await h.service.poll("r")
    h.native.dismiss_question.assert_not_awaited()
    assert len(h.driver.question_timers) == 1
    await h.restart_adapter()
    now[0] = 160
    assert not await h.service.poll("r")
    h.native.dismiss_question.assert_awaited_once_with(SID, "frm_one", message=QUESTION_TIMEOUT_MESSAGE)
    assert not h.driver.question_timers
    assert h.service.snapshot("r")["result"] is None


@pytest.mark.parametrize("reason", ["answered", "session", "permission", "message", "call", "finished"])
async def test_timeout_rechecks_pending_form_and_current_tool(waiting, reason):
    h, now = waiting
    await h.service.poll("r")
    form = h.native.forms.return_value[0]
    if reason == "answered":
        h.native.forms.return_value = []
    elif reason == "session":
        form["sessionID"] = "other"
    elif reason == "permission":
        form["metadata"]["kind"] = "permission"
    elif reason == "finished":
        h.native.history[SID][-1]["content"][0]["state"]["status"] = "completed"
    else:
        form["metadata"]["tool"]["messageID" if reason == "message" else "id"] = "other"
    now[0] += 61
    with h.driver.changes.listen(SID) as changed:
        h.driver._question_due((SID, "frm_one"))
        assert changed.is_set()
    await h.service.poll("r")
    h.native.dismiss_question.assert_not_awaited()


async def test_failed_admission_does_not_interrupt_question(waiting):
    h, _ = waiting
    await h.enqueue("next", deadline_at=None)
    h.native.submit = AsyncMock(side_effect=httpx.ConnectError("offline"))
    with pytest.raises(httpx.ConnectError):
        await h.service.poll("next")
    await h.service.poll("r")
    h.native.dismiss_question.assert_not_awaited()


async def test_native_form_envelope_reaches_frontend_and_clears_timer(waiting, monkeypatch):
    h, _ = waiting
    await h.service.poll("r")
    form = {**h.native.forms.return_value[0], "fields": [{"key": "q0", "type": "string"}]}
    received = asyncio.Event()

    async def stream(response):
        yield {"id": "e1", "created": 100000, "type": "form.created", "data": {"form": form}}
        yield {"id": "e2", "created": 100001, "type": "form.cancelled",
               "data": {"id": form["id"], "sessionID": SID}}
        received.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("agent_adapter.drivers.opencode.driver.sse", stream)
    h.driver.live_task = asyncio.create_task(h.driver.live())
    await asyncio.wait_for(received.wait(), 2)
    assert not h.driver.question_timers
    h.native.forms.return_value = []
    await h.service.poll("r")
    await h.service.poll("r")
    events = [e["data"]["type"] for e in h.service.events("r", 0)
              if e["event"] == "adapter.event" and e["data"]["type"].startswith("question.")]
    assert events == ["question.asked", "question.rejected"]


async def test_ordinary_message_wakes_only_its_own_session_without_sse(waiting):
    h, _ = waiting
    await h.enqueue("next", deadline_at=None)

    async def queue(native, text, metadata):
        h.native.inboxes[SID] = [{**user(metadata["request_id"]), "id": native["message_id"]}]

    h.native.submit = AsyncMock(side_effect=queue)
    with h.driver.changes.listen(SID) as same, h.driver.changes.listen("other") as other:
        assert not await h.service.poll("next")
        assert same.is_set() and not other.is_set()
    await h.service.poll("r")
    h.native.dismiss_question.assert_awaited_once_with(SID, "frm_one", message=None)
    h.native.submit.assert_awaited_once()


@pytest.mark.parametrize("status", [204, 404, 409, 503])
@pytest.mark.parametrize("message", [None, QUESTION_TIMEOUT_MESSAGE])
async def test_session_scoped_dismissal_and_answer_race(status, message):
    def respond(request):
        if request.method == "GET":
            assert request.url.path == "/api/session/s/form"
            return httpx.Response(200, json={"data": [{"id": "frm_one"}]})
        assert request.method == "DELETE"
        assert request.url.path == "/api/session/s/form/frm_one"
        assert dict(request.url.params) == ({} if message is None else {"message": message})
        return httpx.Response(status)

    native = OpenCode({"url": "http://native", "password": "test"})
    await native.close()
    async with httpx.AsyncClient(base_url="http://native", transport=httpx.MockTransport(respond)) as http:
        native.http = http
        assert await native.forms("s") == [{"id": "frm_one"}]
        if status == 503:
            with pytest.raises(httpx.HTTPStatusError):
                await native.dismiss_question("s", "frm_one", message=message)
        else:
            assert await native.dismiss_question("s", "frm_one", message=message) is (status == 204)
