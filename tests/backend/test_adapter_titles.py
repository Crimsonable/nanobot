"""Published events are the source for replay and compatibility response fields."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from support import LocalAdapter
from test_adapter import request, runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("query_first", [True, False])
async def test_queries_cannot_suppress_session_events(tmp_path, monkeypatch, query_first):
    adapter = LocalAdapter(runtime(tmp_path))
    try:
        value = await request(adapter)
        adapter.native.answer({"submit": value, "request_id": "r"}, title="今天日期查询")
        if not query_first:
            await adapter.service.poll("r")
        before = adapter.service.record("r")
        frames = adapter.service.events("r", 0)
        monkeypatch.setattr(adapter.driver, "session", AsyncMock(side_effect=AssertionError("query must only read the journal")))
        responses = await asyncio.gather(*(
            adapter.http.get("/v1/requests/r") for _ in range(3)
        ))
        assert all(r.status_code == 200 for r in responses)
        assert adapter.service.record("r") == before
        assert adapter.service.events("r", 0) == frames

        await adapter.service.poll("r")
        page = (await adapter.http.get("/v1/requests/r/events")).json()
        titles = [f for f in page["events"] if f["event"] == "adapter.session"]
        assert len(titles) == 1 and titles[0]["data"] == {"session_title": "今天日期查询"}
        sessions = [f["data"]["properties"]["info"] for f in page["events"]
                    if f["event"] == "adapter.event" and f["data"]["type"] == "session.updated"]
        assert sessions[-1]["title"] == "今天日期查询"
        assert page["events"][-1]["event"] == "adapter.result"
        assert titles[0]["sequence"] < page["events"][-1]["sequence"]
        assert (await adapter.http.get("/v1/requests/r")).json()["session_title"] == "今天日期查询"
        assert "session_title" not in adapter.service.record("r")
        assert "title_wait_until" not in adapter.service.record("r")
        stream = await adapter.http.get("/v1/requests/r/events/stream")
        assert stream.text.count("event: adapter.session\n") == 1
        resumed = await adapter.http.get("/v1/requests/r/events/stream",
            headers={"Last-Event-ID": str(titles[0]["sequence"])})
        assert "event: adapter.session\n" not in resumed.text
        assert "event: adapter.result\n" in resumed.text
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_session_events_do_not_depend_on_creation_or_message_watermark(tmp_path):
    adapter = LocalAdapter(runtime(tmp_path))
    try:
        value = await request(adapter)
        adapter.native.answer({"submit": value, "request_id": "r"}, title=None)
        adapter.native.jobs = [{"id": "background"}]
        assert not await adapter.service.poll("r")
        # Creation predates this request; delayed lifecycle events also predate
        # the assistant step and the recovered message watermark.
        adapter.driver.events.extend([
            {"id": "rename", "type": "session.renamed", "created": 1050,
             "data": {"sessionID": "ses_test", "title": "今天日期查询"}},
            {"id": "metadata", "type": "session.metadata.updated", "created": 1060,
             "data": {"sessionID": "ses_test", "metadata": {"example": "updated"}}},
        ])
        adapter.native.jobs = []
        assert await adapter.service.poll("r")
        frames = adapter.service.events("r", 0)
        info = next(f["data"]["properties"]["info"] for f in frames
                    if f["event"] == "adapter.event" and f["data"]["id"] == "metadata:0")
        assert info["title"] == "今天日期查询" and info["metadata"] == {"example": "updated"}
        assert len([f for f in frames if f["event"] == "adapter.session"]) == 1
        assert adapter.service.snapshot("r")["session_title"] == "今天日期查询"
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_missing_title_neither_delays_result_nor_triggers_query_side_effects(tmp_path):
    adapter = LocalAdapter(runtime(tmp_path))
    try:
        value = await request(adapter)
        adapter.native.answer({"submit": value, "request_id": "r"}, title=None)
        assert await adapter.service.poll("r")
        before = (await adapter.http.get("/v1/requests/r/events")).json()
        assert before["events"][-1]["event"] == "adapter.result"
        adapter.native.sessions["ses_test"]["title"] = "Unpublished native change"
        response = await adapter.http.get("/v1/requests/r")
        assert response.json()["session_title"] is None
        assert (await adapter.http.get("/v1/requests/r/events")).json() == before
    finally:
        await adapter.close()
