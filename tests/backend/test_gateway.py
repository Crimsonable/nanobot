import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from support import LocalControl

from agent_backend.config import ControlConfig, GatewaySettings
from agent_backend.ingress import Inbound
from channel_gateway.channel_service import ChannelService
from channel_gateway.intake_queue import IntakeQueue
from channel_gateway.server import create_app


@pytest_asyncio.fixture
async def system(tmp_path):
    config = ControlConfig(state_root=tmp_path / "cu", frontends={"web": {"provider": "web"}})
    control = LocalControl(config)
    channels = SimpleNamespace(deliver=AsyncMock(), start=AsyncMock(), stop=AsyncMock(), parsers={})
    app = create_app(config, GatewaySettings(state_root=tmp_path / "gw"), channels, control)
    engine = await control.service.pool.client("b")
    native = engine.native
    app.state.service.backend.client = control.service.pool.client
    yield app, control.service, native
    await app.state.service.close()


async def accept(system, request_id="r", sync=True, stream=False):
    return await system[0].state.service.submit("web", Inbound(user_id="alice", chat_id="chat",
        content="hello", request_id=request_id, stream=stream,
        metadata={"frontend_id": "forged", "provider": "forged"}), sync=sync)


async def answer(system, row, **kwargs):
    system[2].answer(system[1].db.get("request", row["request_id"]), **kwargs)
    return await system[0].state.service.backend.poll(row)


@pytest.mark.asyncio
async def test_result_is_read_from_execution_without_gateway_request_storage(system):
    app, cu, _ = system
    gw = app.state.service
    row = await accept(system)
    result = await answer(system, row)
    assert result.content == "done" and result.usage.output_tokens == 4
    response = await gw.wait(row)
    assert response["metadata"]["provider"] == "web"
    assert response["session_title"] == "Generated conversation title"
    assert "delivery_state" not in response
    assert not gw.db.records("request") and not gw.db.records("native_reply")
    assert not gw.db.db.execute("SELECT name FROM sqlite_master WHERE name='stream_events'").fetchone()
    assert not (gw.settings.state_root / "request-models").exists()
    await cu.observe(cu.db.get("request", "r"))
    assert not cu.pool.busy("b")


@pytest.mark.asyncio
async def test_cu_releases_finished_execution_without_gateway_observer(system):
    app, cu, native = system
    row = await cu.submit("web", Inbound(request_id="orphan", user_id="alice", content="hello"))
    native.answer(row)
    assert cu.pool.busy("b")
    await cu.observe(row)
    assert cu.db.get("request", "orphan")["result"]["status"] == "completed"
    assert not cu.pool.busy("b") and not app.state.service.db.records("request")


@pytest.mark.asyncio
async def test_every_call_is_forwarded_without_gateway_deduplication(system):
    gw = system[0].state.service
    original = gw.intake.submit
    gw.intake.submit = AsyncMock(wraps=original)
    await accept(system)
    await accept(system)
    assert gw.intake.submit.await_count == 2
    assert not gw.db.records("request")


@pytest.mark.asyncio
async def test_uncertain_submission_returns_error_without_recovery_or_local_queue_record(system):
    gw = system[0].state.service
    original = gw.intake.submit
    async def uncertain(frontend, body):
        await original(frontend, body)
        raise httpx.ReadTimeout("lost reply")
    gw.intake.submit = AsyncMock(side_effect=uncertain)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=system[0]), base_url="http://gw") as http:
        response = await http.post("/inbound/web", json={"request_id": "r", "user_id": "alice", "content": "hello"})
    assert response.status_code == 503
    assert gw.intake.submit.await_count == 1 and gw.intake.queue.empty()
    assert not gw.db.records("request") and not gw.tasks


@pytest.mark.asyncio
async def test_memory_queue_is_fifo_bounded_and_cleared_on_shutdown():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def send(frontend, body):
        calls.append(body)
        entered.set()
        await release.wait()
        return body
    queue = IntakeQueue(send, capacity=1, workers=1)
    first = asyncio.create_task(queue.put("web", "first"))
    await entered.wait()
    second = asyncio.create_task(queue.put("web", "second"))
    await asyncio.sleep(0)
    with pytest.raises(HTTPException) as error:
        await queue.put("web", "overflow")
    assert error.value.status_code == 503 and calls == ["first"]
    release.set()
    assert await first == "first" and await second == "second"
    assert calls == ["first", "second"]
    release.clear()
    entered.clear()
    running = asyncio.create_task(queue.put("web", "running"))
    await entered.wait()
    pending = asyncio.create_task(queue.put("web", "pending"))
    await asyncio.sleep(0)
    await queue.close()
    await asyncio.gather(running, pending, return_exceptions=True)
    assert pending.cancelled() and running.cancelled() and queue.queue.empty()
    assert "pending" not in calls


@pytest.mark.asyncio
async def test_background_jobs_delay_json_result(system):
    row = await accept(system)
    system[2].jobs = [{"status": "completed"}]
    assert await answer(system, row) is None
    system[2].jobs = []
    assert (await system[0].state.service.backend.poll(row)).content == "done"


@pytest.mark.asyncio
async def test_missing_bucket_finishes_without_engine_connection(system):
    app, cu, _ = system
    row = await accept(system)
    await cu.pool.missing("b")
    result = await app.state.service.backend.poll(row)
    assert result.error == "BUCKET_MISSING_EXECUTION_INTERRUPTED"


@pytest.mark.asyncio
async def test_async_delivery_uses_only_live_context_and_has_no_outbox(system):
    app = system[0]
    gw = app.state.service
    gw.backend.stream = AsyncMock(side_effect=AssertionError("async delivery must not consume SSE"))
    adapter = await gw.backend.client("b")
    adapter.events = AsyncMock(side_effect=AssertionError("async delivery must not read event pages"))
    gw.channels = ChannelService(gw.config)
    sender = AsyncMock()
    gw.channels.parsers["web"] = SimpleNamespace(post_message=sender, stop=lambda: None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
        response = await http.post("/inbound/web", json={"request_id": "r", "user_id": "alice",
            "chat_id": "chat", "content": "hello", "metadata": {"provider": "forged", "frontend_id": "forged"}})
    assert response.status_code == 200 and response.headers["content-type"].startswith("application/json")
    assert response.json()["request_id"] == "r" and response.json()["status"] != "completed"
    sender.assert_not_awaited()
    system[2].answer(system[1].db.get("request", "r"))
    await asyncio.wait_for(asyncio.gather(*gw.tasks), 5)
    sender.assert_awaited_once()
    payload = sender.call_args.kwargs["payload"]
    assert payload["content"] == "done" and payload["chat_id"] == "chat" and payload["attachments"] == []
    assert payload["metadata"]["request_id"] == "r"
    assert payload["metadata"]["user_id"] == "alice"
    assert payload["metadata"]["frontend_id"] == "web" and payload["metadata"]["provider"] == "web"
    assert payload["metadata"]["session_title"] == "Generated conversation title"
    assert payload["metadata"]["usage"]["output_tokens"] == 4
    gw.backend.stream.assert_not_awaited()
    adapter.events.assert_not_awaited()
    assert not gw.db.records("request")


@pytest.mark.asyncio
async def test_channel_message_is_not_deduplicated_in_gateway(system):
    gw = system[0].state.service
    gw.deliver = AsyncMock()
    payload = {"event": {"user_id": "alice", "chat_id": "chat", "content": "hi",
        "metadata": {"message_id": "same-channel-message"}}}
    await gw.dispatch_channel("web", payload)
    await gw.dispatch_channel("web", payload)
    assert len(system[1].db.records("request")) == 2


@pytest.mark.asyncio
async def test_query_and_cancel_do_not_require_gateway_history(system):
    app, cu, native = system
    remote = await cu.submit("web", Inbound(request_id="external", user_id="alice", content="hello"))
    native.answer(remote)
    assert (await app.state.service.query("web", "external"))["result"]["content"] == "done"
    await cu.submit("web", Inbound(request_id="stop", user_id="alice", content="wait"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
        response = await http.post("/requests/web/stop/cancel")
    assert response.status_code == 200 and response.json()["status"] == "cancelled"
    assert not app.state.service.db.records("request")
