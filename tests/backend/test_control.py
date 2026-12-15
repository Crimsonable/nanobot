import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from support import register_bucket

from agent_backend.config import ControlConfig
from agent_backend.ingress import Inbound
from container_up.server import ControlService, create_app


@pytest.mark.parametrize("mode", ["pool", "individual"])
async def test_project_paths_bind_once_and_recheck_access(control, tmp_path, mode):
    service = control.state.service
    runtime = service.config.bucket_for("web")
    runtime.behavior = mode
    root = runtime.workspace_root / "web/alice"
    project = root / "项目" / "一"
    project.mkdir(parents=True)
    (root / "input.txt").write_text("shared input")
    runtime.permissions_file = tmp_path / "policy.yaml"
    runtime.permissions_file.write_text("defaults: {filesystem: {workspace: read_only}}")
    body = {"user_id": "alice", "chat_id": "one", "request_id": "r1", "content": "review",
            "attachments": [{"path": "input.txt"}], "project_path": "./项目/一/"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url="http://cu") as http:
        async def post(**changes):
            return await http.post("/internal/submit/web", json={**body, **changes})

        first = await post()
        assert first.status_code == 200, first.text
        sid = first.json()["submit"]["session_id"]
        native = await service.pool.client(first.json()["bucket_id"])
        assert native.sessions[sid]["location"]["directory"] == str(project)
        assert str(root / "input.txt") in native.history[sid][0]["text"]
        retry = await post(project_path=project.as_posix())
        assert retry.json() == first.json() and len(native.submissions) == 1
        del body["project_path"]
        assert (await post(request_id="r2")).json()["submit"]["session_id"] == sid
        assert (await post(request_id="r3", project_path=root.as_posix())).status_code == 409
        second = await post(request_id="r3", chat_id="two", project_path=project.as_posix())
        assert second.json()["submit"]["session_id"] != sid
        runtime.permissions_file.write_text("defaults: {filesystem: {workspace: none}}")
        assert (await post(request_id="r4")).status_code == 403
        runtime.permissions_file.write_text("{}")
        project.rmdir()
        assert (await post(request_id="r4")).status_code == 404
        assert service.db.get("request", "r4") is None


async def test_project_rejections_leave_no_session(control):
    service = control.state.service
    root = service.config.bucket_for("web").workspace_root / "web/alice"
    root.mkdir(parents=True)
    (root / "file").touch()
    other = root.with_name("alice-2")
    other.mkdir()
    cases = [(other.as_posix(), 403), ("../alice-2", 403), ("missing", 404), ("file", 403)]
    if os.name == "posix":
        (root / "link").symlink_to(other, target_is_directory=True)
        cases.append(("link", 403))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url="http://cu") as http:
        for path, status in cases:
            response = await http.post("/internal/submit/web", json={"user_id": "alice", "content": "hi",
                                                                     "project_path": path})
            assert response.status_code == status, (path, response.text)
    assert not service.db.records("session") and not service.db.records("request")


async def test_retry_after_lost_session_creation_keeps_the_project(control, monkeypatch):
    service = control.state.service
    project = service.config.bucket_for("web").workspace_root / "web/alice/project"
    project.mkdir(parents=True)
    native = await service.pool.client("b")
    ensure = native.create_session

    async def lose_reply(*args):
        await ensure(*args)
        raise httpx.ReadTimeout("lost session creation reply")

    msg = Inbound(request_id="retry", user_id="alice", content="hello", project_path="project")
    with monkeypatch.context() as patch:
        patch.setattr(native, "create_session", lose_reply)
        with pytest.raises(httpx.ReadTimeout):
            await service.submit("web", msg)
    [catalog] = service.db.records("session")
    assert not catalog["provisioned"] and catalog["project_path"] == "project"
    row = await service.submit("web", msg.model_copy(update={"project_path": None}))
    assert row["submit"]["session_id"] == catalog["session_id"]
    assert native.sessions[catalog["session_id"]]["location"]["directory"] == str(project)


async def test_project_removed_between_prepare_and_admission_releases_capacity(control, monkeypatch):
    service = control.state.service
    project = service.config.bucket_for("web").workspace_root / "web/alice/project"
    project.mkdir(parents=True)
    native = await service.pool.client("b")
    submit = native.submit

    async def remove_then_submit(*args):
        project.rmdir()
        return await submit(*args)

    monkeypatch.setattr(native, "submit", remove_then_submit)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url="http://cu") as http:
        response = await http.post("/internal/submit/web", json={"user_id": "alice", "content": "hi",
            "request_id": "removed", "project_path": "project"})
    assert response.status_code == 404
    assert service.db.get("request", "removed")["result"]["status"] == "failed"
    assert not service.pool.busy("b")


@pytest.fixture
def control(tmp_path):
    app = create_app(
        ControlConfig(state_root=tmp_path / "cu", frontends={"web": {"provider": "web"}})
    )
    register_bucket(app.state.service)
    yield app
    app.state.service.db.close()


@pytest.mark.asyncio
async def test_concurrent_output_reads_wait_for_retirement_and_wake_once(control):
    service = control.state.service
    pool = service.pool
    bucket = service.db.get("bucket", "b")
    service.db.put("bucket", "b", {**bucket, "status": "draining"})
    stopped = pool.stopped.setdefault("b", asyncio.Event())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url="http://cu") as http:
        path = "/internal/buckets/b"
        reads = [asyncio.create_task(http.get(path, params={"for_output": True})) for _ in range(4)]
        async with asyncio.timeout(3):
            while not pool.pins.get("b"):
                await asyncio.sleep(0)
        assert not pool.manager.created and not any(task.done() for task in reads)
        service.db.put("bucket", "b", {**bucket, "status": "idle"})
        assert (await http.get(path)).status_code == 404
        stopped.set()
        for response in await asyncio.gather(*reads):
            assert response.status_code == 200 and response.json()["status"] == "running"
        assert pool.manager.created == ["b"]
        service.db.put("bucket", "b", {**bucket, "status": "idle"})
        pool.manager.missing.add("b")
        assert (await http.get(path, params={"for_output": True})).status_code == 404
        assert pool.manager.created == ["b"] and not pool.pins["b"]


@pytest.mark.asyncio
async def test_native_admission_idempotency_and_result_ownership(control):
    service = control.state.service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=control), base_url="http://control"
    ) as http:
        body = {
            "request_id": "r",
            "user_id": "alice",
            "chat_id": "chat",
            "content": "hello",
            "metadata": {"user_id": "forged"},
        }
        first = await http.post("/internal/submit/web", json=body)
        assert first.status_code == 200, first.text
        row = first.json()
        assert row["submit"]["identity"] == {"frontend_id": "web", "user_id": "alice"}
        assert (await http.post("/internal/submit/web", json=body)).json() == row
        native = await service.pool.client("b")
        assert len(native.inputs) == len(native.submissions) == 1
        assert (
            await http.post("/internal/submit/web", json={**body, "content": "different"})
        ).status_code == 409
        assert (await http.get("/internal/requests/foreign/r")).status_code == 404
        assert (await http.post("/internal/requests/web/r/collected", json={})).status_code == 404
        native.answer(row)
        await service.observe(row)
        assert not service.pool.busy("b")
        assert service.db.get("request", "r")["result"] == {
            "request_id": "r",
            "status": "completed",
            "error": None,
        }


@pytest.mark.asyncio
async def test_uncertain_native_admission_reuses_durable_input_id(control):
    service = control.state.service
    native = await service.pool.client("b")
    original = native.submit

    async def lose_reply(*args):
        await original(*args)
        raise httpx.ReadTimeout("lost reply")

    native.submit = lose_reply
    row = await service.submit("web", Inbound(request_id="r", user_id="alice", content="hello"))
    assert not row.get("admitted") and len(native.inputs) == 1
    waiter = asyncio.create_task(service.wait_admission("web", "r"))
    await asyncio.sleep(0)
    assert not waiter.done()
    native.submit = original
    again = await service.submit("web", Inbound(request_id="r", user_id="alice", content="hello"))
    assert await asyncio.wait_for(waiter, 2) == again
    assert again["admitted"] and again["submit"] == row["submit"] and len(native.inputs) == 1


async def test_stream_completes_by_notification_without_a_reader_or_control_poll(control, monkeypatch):
    service = control.state.service
    service.config.limits.request_seconds = 1
    worker = asyncio.create_task(service.recover())
    await asyncio.sleep(0)
    try:
        row = await service.submit("web", Inbound(request_id="r", user_id="alice", content="hi", stream=True))
        assert row["submit"]["deadline_at"] is None
        adapter = await service.pool.client("b")
        snapshot = AsyncMock(side_effect=AssertionError("control polled an admitted request"))
        monkeypatch.setattr(adapter, "snapshot", snapshot)
        await asyncio.sleep(1.1)
        assert not await adapter.service.poll("r")
        adapter.answer(row)
        assert await adapter.service.poll("r")
        assert service.pool.busy("b")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=control), base_url="http://cu") as http:
            async def notify(status):
                path = "/internal/buckets/b/result"
                assert (await http.post(path, json=status)).status_code == 401
                headers = {"Authorization": "Bearer test"}
                for _ in range(2):  # A lost acknowledgement can duplicate a delivery.
                    assert (await http.post(path, json=status, headers=headers)).status_code == 200

            adapter.service.report_result = notify
            await asyncio.wait_for(adapter.service.run("r"), timeout=3)
        assert service.request("web", "r")["result"]["status"] == "completed"
        assert not adapter.service.db.records("pending_report") and not service.pool.busy("b")
        snapshot.assert_not_awaited()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_is_native_and_releases_capacity(control):
    service = control.state.service
    await service.submit("web", Inbound(request_id="r", user_id="alice", content="hello"))
    native = await service.pool.client("b")
    native.native.cancel_input = AsyncMock()
    await service.cancel("r")
    native.native.cancel_input.assert_awaited_once_with(native.service.record("r")["checkpoint"]["native"])
    assert service.db.get("request", "r")["result"]["status"] == "cancelled"
    assert not service.pool.busy("b")


async def test_terminal_ack_and_capacity_release_retry_together(control, monkeypatch):
    service = control.state.service
    row = await service.submit("web", Inbound(request_id="r", user_id="alice", content="hello"))
    adapter = await service.pool.client("b")
    adapter.answer(row)
    release = service.pool.release

    def fail_after_release(key):
        release(key)
        raise OSError("release interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(service.pool, "release", fail_after_release)
        with pytest.raises(OSError, match="release interrupted"):
            await service.observe(row)
    assert not service.request("web", "r").get("result") and service.pool.busy("b")
    await service.observe(row)
    assert service.request("web", "r")["result"] == {"request_id": "r", "status": "completed", "error": None}
    assert not service.pool.busy("b")


@pytest.mark.parametrize("wrong_id", ["snapshot", "result"])
async def test_mismatched_cancel_ack_cannot_complete_another_request(control, monkeypatch, wrong_id):
    service = control.state.service
    for rid in ("r", "other"):
        await service.submit("web", Inbound(request_id=rid, user_id="alice", chat_id=rid, content="hello"))
    adapter = await service.pool.client("b")
    reply = {"request_id": "other" if wrong_id == "snapshot" else "r", "session_id": "s",
             "status": "completed", "result": {"request_id": "other" if wrong_id == "result" else "r",
                                                "status": "completed"}}
    monkeypatch.setattr(adapter, "cancel", AsyncMock(return_value=reply))
    with pytest.raises(httpx.RemoteProtocolError, match="request ID mismatch"):
        await service.cancel("r")
    assert service.request("web", "r")["cancel_requested"]
    assert all(not service.request("web", rid).get("result") for rid in ("r", "other"))


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("lost_reply", [False, True])
async def test_cu_resumes_cancellation_from_disk(control, monkeypatch, expired, lost_reply):
    service = control.state.service
    row = await service.submit("web", Inbound(request_id="r", user_id="alice", content="hello"))
    adapter = await service.pool.client("b")
    cancel = adapter.cancel

    async def unavailable(rid, *, expired):
        if lost_reply:
            await cancel(rid, expired=expired)
        raise httpx.ReadTimeout("connection lost")

    monkeypatch.setattr(adapter, "cancel", unavailable)
    with pytest.raises(httpx.ReadTimeout):
        await service.cancel("r", expired=expired)
    saved = service.db.get("request", "r")
    assert saved["cancel_requested"] and saved["cancel_expired"] is expired
    saved["submit"]["deadline_at"] = 1
    service.db.put("request", "r", saved)
    service.db.close()

    resumed = ControlService(service.config)
    try:
        resumed.pool.client = AsyncMock(return_value=adapter)
        retry = AsyncMock(wraps=cancel)
        monkeypatch.setattr(adapter, "cancel", retry)
        await resumed._recover_request(row)
        terminal = resumed.db.get("request", "r")["result"]
        assert terminal == {"request_id": "r", "status": "failed" if expired else "cancelled",
                            "error": "REQUEST_TIMEOUT" if expired else None}
        assert not resumed.pool.busy("b")
        if lost_reply:
            retry.assert_not_awaited()
        else:
            retry.assert_awaited_once_with("r", expired=expired)
    finally:
        resumed.db.close()


async def test_late_admission_ack_keeps_terminal_state(control, monkeypatch):
    service = control.state.service
    adapter = await service.pool.client("b")
    submit = adapter.submit

    async def lose_bucket_before_ack(*args):
        await submit(*args)
        service.interrupt_bucket_requests("b")

    monkeypatch.setattr(adapter, "submit", lose_bucket_before_ack)
    row = await service.submit("web", Inbound(request_id="r", user_id="alice", content="hello"))
    assert row["status"] == row["result"]["status"] == "failed"
    assert row["result"]["error"] == "BUCKET_MISSING_EXECUTION_INTERRUPTED"


@pytest.mark.parametrize("expired", [False, True])
async def test_cancel_before_adapter_admission_uses_cu_result(control, monkeypatch, expired):
    service = control.state.service
    adapter = await service.pool.client("b")
    submit = AsyncMock(side_effect=httpx.ConnectError("not admitted"))
    monkeypatch.setattr(adapter, "submit", submit)
    row = await service.submit("web", Inbound(request_id="r", user_id="alice", content="hello"))
    assert not row.get("admitted")
    if expired:
        row["submit"]["deadline_at"] = 1
        service.db.put("request", "r", row)
        await service._recover_request(row)
    else:
        await service.cancel("r")
    assert service.db.get("request", "r")["result"] == {
        "request_id": "r", "status": "failed" if expired else "cancelled",
        "error": "REQUEST_TIMEOUT" if expired else None}
    submit.assert_awaited_once()
    assert not service.pool.busy("b")


@pytest.mark.asyncio
async def test_input_attachments_are_references_and_native_metadata_is_trusted(control):
    service = control.state.service
    row = await service.submit(
        "web",
        Inbound(
            request_id="r",
            user_id="alice",
            content="hi",
            attachments=[{"url": "https://example.test/image.png", "filename": "image.png"}],
            metadata={"managed": {"request_id": "fake"}},
        ),
    )
    native = await service.pool.client("b")
    message = native.history[row["submit"]["session_id"]][0]
    assert "https://example.test/image.png" in message["text"]
    assert message["metadata"]["managed"]["request_id"] == "r"


def test_active_channels_import_without_environment_configuration():
    import os
    import subprocess
    import sys

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("BUCKET_", "SOURCE_", "GATEWAY_", "MINIO_"))
    }
    script = "\n".join(
        [
            "import sys",
            "import container_up.server, channel_gateway.qxt_im_tool, channel_gateway.web_im_tool",
            "assert 'container_up.settings' not in sys.modules",
        ]
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
