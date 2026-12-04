import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_gateway import accept, answer
from test_gateway import system as system

from channel_gateway.channel_service import ChannelService
from agent_adapter.drivers.opencode.client import OpenCode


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
        return httpx.Response(200, json={"data": sessions["s"]}) if "s" in sessions else httpx.Response(404)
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


@pytest.mark.asyncio
async def test_session_events_are_collected_until_native_work_finishes(system):
    gw = system[0].state.service
    row = await accept(system)
    system[2].jobs = [{"id": "background"}]
    assert await answer(system, row, title=None) is None
    sid = system[1].db.get("request", "r")["submit"]["session_id"]
    system[2].sessions[sid]["title"] = "Delayed title"
    system[2].jobs = []
    response = await gw.wait(row)
    assert response["content"] == "done" and response["session_title"] == "Delayed title"


@pytest.mark.asyncio
async def test_query_reads_published_events_without_fetching_late_native_state(system):
    row = await accept(system)
    assert (await answer(system, row, title=None)).content == "done"
    sid = system[1].db.get("request", "r")["submit"]["session_id"]
    system[2].sessions[sid]["title"] = "Late title"
    response = await system[0].state.service.query("web", "r")
    assert response["session_title"] is None


@pytest.mark.asyncio
async def test_web_callback_includes_native_title(system):
    gw = system[0].state.service
    row = await accept(system)
    result = await answer(system, row, title="Callback title")
    channels = ChannelService(gw.config)
    parser = SimpleNamespace(post_message=AsyncMock())
    channels.parsers["web"] = parser
    await channels.deliver(row, result)
    assert parser.post_message.call_args.kwargs["payload"]["metadata"]["session_title"] == "Callback title"
