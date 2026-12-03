import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_gateway import accept, answer
from test_gateway import system as system

from agent_backend.models import Result
from agent_adapter.drivers.opencode.client import OpenCode
from channel_gateway.channel_service import ChannelService


@pytest.mark.asyncio
async def test_native_session_creation_leaves_title_to_opencode():
    sessions, created = {}, []
    owner = {"frontend_id": "web", "user_id": "alice", "chat_id": "chat"}

    def respond(request):
        if request.method == "POST":
            body = json.loads(request.content)
            created.append(body)
            sessions[body["id"]] = body
            return httpx.Response(200, json={"data": body})
        info = sessions.get("s")
        return httpx.Response(200, json={"data": info}) if info else httpx.Response(404)

    native = OpenCode({"url": "http://native", "password": "test"})
    await native.http.aclose()
    native.http = httpx.AsyncClient(base_url="http://native", transport=httpx.MockTransport(respond))
    try:
        await native.create_session("s", Path("workspace"), owner)
        assert "title" not in created[0]
        sessions["s"]["title"] = "Existing title"
        assert (await native.create_session("s", Path("workspace"), owner))["title"] == "Existing title"
        assert len(created) == 1
    finally:
        await native.close()


def title_events(gw):
    return [json.loads(row["data"]) for row in gw.db.db.execute(
        "SELECT data FROM stream_events WHERE request_id='r' AND name='gateway.session' ORDER BY seq")]


@pytest.mark.asyncio
async def test_title_snapshot_precedes_assistant_and_survives_missing_live_events(system):
    app, cu, native = system
    gw = app.state.service
    row = await accept(system, sync=True, stream=True)
    assert gw.response(row)["session_title"] is None
    sid = cu.db.get("request", "r")["submit"]["session_id"]
    native.sessions[sid]["title"] = "分析施工现场隐患"
    native.sessions["child"] = {"id": "child", "parentID": sid, "title": "Child title"}
    native.history["child"] = []
    await gw.backend.poll("r")
    assert not gw.db.get("request", "r").get("result")
    assert title_events(gw) == [{"request_id": "r", "frontend_id": "web", "user_id": "alice",
                                 "chat_id": "chat", "session_title": "分析施工现场隐患"}]
    await gw.backend.poll("r")
    assert len(title_events(gw)) == 1
    await answer(system)
    assert gw.response(gw.db.get("request", "r"))["session_title"] == "分析施工现场隐患"


@pytest.mark.asyncio
async def test_reply_waits_for_delayed_title_and_query_returns_it(system):
    app, cu, native = system
    gw = app.state.service
    await accept(system, sync=True, stream=True)
    await answer(system, title=None)
    assert not gw.db.get("request", "r").get("result")
    until = cu.pool.manager.natives["b"].service.record("r")["title_wait_until"]
    await gw.backend.poll("r")
    assert cu.pool.manager.natives["b"].service.record("r")["title_wait_until"] == until
    sid = cu.db.get("request", "r")["submit"]["session_id"]
    native.sessions[sid]["title"] = "Delayed title"
    await gw.backend.poll("r")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
        response = await http.get("/requests/web/r")
        assert response.json()["status"] == "completed"
        assert response.json()["session_title"] == "Delayed title"
    frames = list(gw.db.db.execute("SELECT name, data FROM stream_events WHERE request_id='r' ORDER BY seq"))
    assert frames[-2]["name"] == "gateway.session"
    assert frames[-1]["name"] == "gateway.result"
    assert json.loads(frames[-1]["data"])["session_title"] == "Delayed title"


@pytest.mark.asyncio
async def test_title_timeout_keeps_reply_and_query_recovers_late_title(system, monkeypatch):
    app, cu, native = system
    gw = app.state.service
    monkeypatch.setattr("agent_adapter.service.TITLE_WAIT_SECONDS", 0)
    await accept(system, sync=True, stream=True)
    await answer(system, title=None)
    row = gw.db.get("request", "r")
    assert row["result"]["status"] == "completed"
    assert gw.response(row)["session_title"] is None
    seq = gw.streams.last_seq("r")
    await gw.backend.poll("r")
    sid = cu.db.get("request", "r")["submit"]["session_id"]
    native.sessions[sid]["title"] = "Late title"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
        body = (await http.get("/requests/web/r")).json()
    assert body["content"] == "done" and body["session_title"] == "Late title"
    assert gw.streams.last_seq("r") == seq  # A completed SSE log remains immutable.


@pytest.mark.asyncio
async def test_title_query_failure_does_not_hide_completed_reply(system, monkeypatch):
    app, _, _ = system
    gw = app.state.service
    monkeypatch.setattr("agent_adapter.service.TITLE_WAIT_SECONDS", 0)
    await accept(system)
    await answer(system, title=None)
    gw.backend.refresh_title = AsyncMock(side_effect=httpx.ConnectError("offline"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
        response = await http.get("/requests/web/r")
    assert response.status_code == 200
    assert response.json()["content"] == "done" and response.json()["session_title"] is None


@pytest.mark.asyncio
async def test_cancellation_does_not_wait_for_title(system):
    app, cu, _ = system
    gw = app.state.service
    await accept(system)
    await answer(system, title=None)
    assert not gw.db.get("request", "r").get("result")
    await cu.cancel("r")
    await gw.backend.poll("r")
    assert gw.db.get("request", "r")["result"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_web_callback_includes_native_title_in_metadata(system):
    app, _, _ = system
    gw = app.state.service
    await accept(system)
    await answer(system, title="Callback title")
    row = gw.db.get("request", "r")
    channels = ChannelService(gw.config)
    parser = SimpleNamespace(post_message=AsyncMock())
    channels.parsers["web"] = parser
    await channels.deliver(row, Result.model_validate(row["result"]))
    assert parser.post_message.call_args.kwargs["payload"]["metadata"]["session_title"] == "Callback title"
