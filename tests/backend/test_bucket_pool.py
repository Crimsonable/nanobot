import asyncio
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from support import configure_pool, message_id, register_bucket

from agent_backend.config import BucketSettings, ControlConfig
from agent_backend.ingress import Inbound
from agent_backend.models import ExecutionStatus, Identity, Submit
from container_up.journal import ControlJournal
from container_up.server import ControlService
from container_up.session_manager import SessionManager


@pytest.fixture
def service(tmp_path):
    config = ControlConfig(
        state_root=tmp_path / "cu",
        frontends={f: {"provider": "web"} for f in ["web", "other"]},
        bucket_templates={
            f: BucketSettings(workspace_root=tmp_path / "users") for f in ["web", "other"]
        },
        frontend_idle_ttl_seconds={"web": 1, "other": 0},
        bucket_pool={"max_sessions_per_bucket": 2},
    )
    value = ControlService(config)
    configure_pool(value)
    yield value
    value.db.close()


async def submit(service, user, request, chat="chat", frontend="web"):
    return await service.submit(
        frontend, Inbound(user_id=user, chat_id=chat, content="hello", request_id=request)
    )


async def collected(service, row):
    adapter = await service.pool.client(row["bucket_id"])
    if not adapter.service.record(row["request_id"]).get("result"):
        timeline = adapter.history[row["submit"]["session_id"]]
        start = next(i for i, m in enumerate(timeline) if m["id"] == message_id(row))
        end = next((i for i in range(start + 1, len(timeline)) if timeline[i]["type"] == "user"), len(timeline))
        if not any(m["type"] == "idle" for m in timeline[start:end]):
            adapter.answer(row)
        await adapter.service.poll(row["request_id"])
    service.complete(ExecutionStatus(request_id=row["request_id"], status="completed"))


def expire(service):
    for bucket in service.db.records("bucket"):
        service.db.put(
            "bucket", bucket["bucket_id"], {**bucket, "last_active_at": time.time() - 10,
                                         "native_idle_since": time.time() - 10}
        )


@pytest.fixture
async def previous_session(service):
    register_bucket(service, "a")
    row = await submit(service, "alice", "previous")
    native = await service.pool.client("a")
    native.answer(row)
    await collected(service, row)
    assert not service.pool.bindings("a")
    return row, native


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_original_bucket_precedes_less_loaded_bucket(service, previous_session, restart):
    previous, source = previous_session
    await submit(service, "bob", "busy")
    register_bucket(service, "b")
    if restart:
        service.db.close()
        service.db = ControlJournal(service.config.state_root / "control.sqlite")
        service.pool.db = service.db
        service.sessions = SessionManager(service.config, service.db, service.pool)
    source.export_session = AsyncMock(side_effect=AssertionError("unnecessary migration"))
    again = await submit(service, "alice", "again")
    assert again["bucket_id"] == "a"
    assert again["submit"]["session_id"] == previous["submit"]["session_id"]
    assert len(service.pool.bindings("a")) == 2
    assert not service.pool.bindings("b")
    assert not source.deleted
    assert not service.db.records("migration")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["creating", "idle", "draining"])
async def test_original_bucket_can_finish_startup_or_shutdown_and_resume(
    service, previous_session, status
):
    previous, source = previous_session
    register_bucket(service, "b")
    service.db.put("bucket", "a", {**service.db.get("bucket", "a"), "status": status})
    source.export_session = AsyncMock(side_effect=AssertionError("unnecessary migration"))
    entered = asyncio.Event()
    original_ready = service.pool.ready

    async def ready(bucket_id, **kwargs):
        entered.set()
        return await original_ready(bucket_id, **kwargs)

    service.pool.ready = ready
    task = asyncio.create_task(submit(service, "alice", "again"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        key = Submit.model_validate(previous["submit"]).session_key
        assert service.db.get("binding", key)["bucket_id"] == "a"
        if status == "draining":
            assert not task.done()
            service.db.put("bucket", "a", {**service.db.get("bucket", "a"), "status": "idle"})
            service.pool.stopped["a"].set()
        again = await asyncio.wait_for(task, 10)
        assert again["bucket_id"] == "a"
        assert again["submit"]["session_id"] == previous["submit"]["session_id"]
        assert service.db.get("bucket", "a")["status"] == "running"
        assert service.pool.manager.created == ["a"]
        assert not source.deleted
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False])
async def test_existing_binding_stays_in_full_bucket_while_execution_pending(service, completed):
    register_bucket(service, "a")
    previous = await submit(service, "alice", "previous")
    await submit(service, "bob", "busy")
    register_bucket(service, "b")
    if completed:
        service.complete(ExecutionStatus(request_id="previous", status="completed"))
    again = await submit(service, "alice", "again")
    assert again["bucket_id"] == "a"
    assert again["submit"]["session_id"] == previous["submit"]["session_id"]
    assert len(service.pool.bindings("a")) == 2
    assert not service.pool.bindings("b")
    await collected(service, previous)
    assert len(service.pool.bindings("a")) == 2
    await collected(service, again)
    assert len(service.pool.bindings("a")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["user", "chat", "frontend"])
async def test_original_bucket_affinity_uses_full_business_session_key(
    service, previous_session, field
):
    previous, source = previous_session
    await submit(service, "bob", "busy")
    register_bucket(service, "b", frontend_id="other" if field == "frontend" else "web")
    values = {"user": "alice", "chat": "chat", "frontend": "web"}
    values[field] = "other"
    new = await submit(service, request="new", **values)
    assert new["bucket_id"] == "b"
    assert new["submit"]["session_id"] != previous["submit"]["session_id"]
    assert previous["submit"]["session_id"] in source.sessions
    assert not source.deleted


@pytest.mark.asyncio
@pytest.mark.parametrize("already_missing", [False, True])
async def test_missing_original_bucket_does_not_loop_on_affinity(
    service, previous_session, already_missing
):
    previous, source = previous_session
    register_bucket(service, "b")
    service.pool.manager.missing.add("a")
    if already_missing:
        service.db.put(
            "bucket", "a", {**service.db.get("bucket", "a"), "status": "missing", "opencode": None}
        )
    again = await asyncio.wait_for(submit(service, "alice", "again"), 10)
    assert again["bucket_id"] == "b"
    assert again["submit"]["session_id"] == previous["submit"]["session_id"]
    assert source.deleted == [previous["submit"]["session_id"]]
    assert not service.db.records("migration")


@pytest.mark.asyncio
async def test_concurrent_returns_cannot_both_claim_last_original_slot(service, previous_session):
    previous, source = previous_session
    other = await submit(service, "bob", "other")
    source.answer(other)
    await collected(service, other)
    service.config.bucket_pool.max_sessions_per_bucket = 1
    register_bucket(service, "b")
    rows = await asyncio.gather(
        submit(service, "alice", "alice-next"), submit(service, "bob", "bob-next")
    )
    assert {row["bucket_id"] for row in rows} == {"a", "b"}
    assert len(service.pool.bindings("a")) == len(service.pool.bindings("b")) == 1
    for before, after in zip([previous, other], rows, strict=True):
        assert before["submit"]["session_id"] == after["submit"]["session_id"]
        native = await service.pool.client(after["bucket_id"])
        history = native.history[after["submit"]["session_id"]]
        assert history[0]["id"] == message_id(before)
        assert history[-1]["id"] == message_id(after)


@pytest.mark.asyncio
async def test_concurrent_capacity_and_same_user_independent_chats(service):
    rows = await asyncio.gather(
        *(submit(service, "alice", f"r{i}", chat=f"chat{i}") for i in range(5))
    )
    assert len({r["bucket_id"] for r in rows}) == 3
    assert len({r["submit"]["session_id"] for r in rows}) == 5
    assert len({service.db.get("binding", Submit.model_validate(r["submit"]).session_key)["workspace_path"] for r in rows}) == 1
    again = await submit(service, "alice", "again", chat="chat0")
    assert again["submit"]["session_id"] == rows[0]["submit"]["session_id"]
    assert len(service.pool.manager.created) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["running", "creating"])
async def test_new_session_uses_occupied_bucket_before_idle_countdown(service, status):
    register_bucket(service, "active")
    await submit(service, "alice", "first")
    register_bucket(service, "empty")
    service.config.frontend_idle_ttl_seconds["web"] = 60
    service.db.put("bucket", "active", {**service.db.get("bucket", "active"), "status": status})

    assert (await submit(service, "bob", "second"))["bucket_id"] == "active"
    assert (await submit(service, "carol", "third"))["bucket_id"] == "empty"


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl", [0, None])
async def test_without_countdown_new_session_prefers_less_loaded_bucket(service, ttl):
    register_bucket(service, "active")
    await submit(service, "alice", "first")
    register_bucket(service, "empty")
    if ttl is None:
        del service.config.frontend_idle_ttl_seconds["web"]
    assert (await submit(service, "bob", "second"))["bucket_id"] == "empty"


@pytest.mark.asyncio
async def test_returning_session_uses_original_bucket_during_countdown(service):
    service.config.bucket_pool.max_sessions_per_bucket = 1
    original = await submit(service, "alice", "a")
    active = await submit(service, "bob", "b")
    await collected(service, original)
    service.config.bucket_pool.max_sessions_per_bucket = 2
    resumed = await submit(service, "alice", "a-next")
    assert resumed["bucket_id"] == original["bucket_id"] != active["bucket_id"]
    assert resumed["submit"]["session_id"] == original["submit"]["session_id"]


@pytest.mark.asyncio
async def test_idle_countdown_starts_at_last_release_and_longest_remaining_wins(service, monkeypatch):
    clock = Mock()
    monkeypatch.setattr("container_up.bucket_scheduler.time", clock)
    service.config.frontend_idle_ttl_seconds["web"] = 60
    clock.time.return_value = 100
    first = await submit(service, "alice", "a")
    second = await submit(service, "bob", "b")
    third = await submit(service, "carol", "c")
    older, newer = first["bucket_id"], third["bucket_id"]
    assert older == second["bucket_id"] != newer

    clock.time.return_value = 200
    await collected(service, first)
    await service.pool.sweep()
    assert not service.pool.manager.scaled
    clock.time.return_value = 300
    await collected(service, second)
    await service.pool.sweep()
    clock.time.return_value = 330
    await collected(service, third)
    await service.pool.sweep()
    assert not service.pool.manager.scaled
    assert service.db.get("bucket", older)["last_active_at"] == 300
    assert service.db.get("bucket", newer)["last_active_at"] == 330

    clock.time.return_value = 345
    assert (await submit(service, "dave", "d"))["bucket_id"] == newer
    clock.time.return_value = 360
    await service.pool.sweep()
    assert service.pool.manager.scaled == [(older, 0)]


@pytest.mark.asyncio
async def test_draining_bucket_rediscovers_endpoint_without_waking(service, monkeypatch):
    register_bucket(service, "a")
    service.config.frontend_idle_ttl_seconds["web"] = 1
    bucket = service.db.get("bucket", "a")
    del bucket["adapter"]
    service.db.put("bucket", "a", {**bucket, "status": "draining"})
    endpoint = {"url": "http://current-pod", "token": "test"}
    service.pool.manager.endpoint = AsyncMock(side_effect=[None, endpoint, endpoint, endpoint])
    adapter = AsyncMock()
    adapter.status.side_effect = [{"busy": True}, {"busy": False}, {"busy": False}, {"busy": False}]
    factory = Mock(return_value=adapter)
    monkeypatch.setattr("container_up.bucket_scheduler.AdapterClient", factory)
    monkeypatch.delattr(service.pool, "client")  # Exercise the real client's endpoint lookup.
    service.pool.ready = AsyncMock(side_effect=AssertionError("woke a draining bucket"))

    await service.pool.sweep()
    await service.pool.sweep()
    assert not service.pool.manager.scaled
    await service.pool.sweep()
    assert service.db.get("bucket", "a")["status"] == "running"
    expire(service)
    await service.pool.sweep()
    factory.assert_called_once_with(endpoint)
    assert service.pool.manager.scaled == [("a", 0)]
    assert service.db.get("bucket", "a")["status"] == "idle"


@pytest.mark.asyncio
async def test_drain_resumes_after_replica_count_reached_zero(service):
    register_bucket(service, "a")
    service.db.put("bucket", "a", {**service.db.get("bucket", "a"), "status": "draining"})
    service.pool.manager.desired_replicas = AsyncMock(return_value=0)
    service.pool.manager.wait_stopped = AsyncMock()
    service.pool.manager.endpoint = AsyncMock(side_effect=AssertionError("no running Pod"))
    await service.pool.sweep()
    service.pool.manager.wait_stopped.assert_awaited_once_with("a")
    assert service.db.get("bucket", "a")["status"] == "idle"
    assert service.pool.stopped["a"].is_set()


@pytest.mark.asyncio
async def test_collected_output_releases_capacity_and_native_idle_controls_retirement(service):
    row = await submit(service, "alice", "r")
    expire(service)
    service.complete(ExecutionStatus(request_id="r", status="completed"))
    await service.pool.sweep()
    assert not service.pool.manager.scaled
    await collected(service, row)
    expire(service)
    native = await service.pool.client(row["bucket_id"])
    native.jobs = [{"id": "background"}]
    await service.pool.sweep()
    assert not service.pool.manager.scaled
    native.jobs = []
    await service.pool.sweep()
    assert not service.pool.manager.scaled  # Native work ending starts a fresh countdown.
    expire(service)
    await service.pool.sweep()
    assert service.pool.manager.scaled == [(row["bucket_id"], 0)]
    assert (await submit(service, "alice", "r"))["result"]["status"] == "completed"
    assert len(service.pool.manager.created) == 1


@pytest.mark.asyncio
async def test_frontend_pool_ownership_and_zero_ttl(service):
    first = await submit(service, "alice", "first")
    second = await submit(service, "alice", "second", frontend="other")
    assert first["bucket_id"] != second["bucket_id"]
    for row in [first, second]:
        await collected(service, row)
    expire(service)
    await service.pool.sweep()
    assert service.pool.manager.scaled == [(first["bucket_id"], 0)]


@pytest.mark.asyncio
async def test_native_idle_can_retire_with_stale_admitted_control_request(service):
    row = await submit(service, "alice", "stale")
    adapter = await service.pool.client(row["bucket_id"])
    adapter.native.working.clear()
    assert service.pool.busy(row["bucket_id"])
    assert not service.pool.protected(row["bucket_id"])
    await service.pool.sweep()
    assert "native_idle_since" in service.db.get("bucket", row["bucket_id"])
    expire(service)
    await service.pool.sweep()
    assert service.pool.manager.scaled == [(row["bucket_id"], 0)]


@pytest.mark.asyncio
async def test_idle_retirement_collects_result_after_lost_notification(service):
    row = await submit(service, "alice", "lost-report")
    adapter = await service.pool.client(row["bucket_id"])
    adapter.answer(row)
    await adapter.service.poll(row["request_id"])
    assert not service.db.get("request", row["request_id"]).get("result")
    expire(service)
    await service.pool.sweep()
    assert service.db.get("request", row["request_id"])["result"]["status"] == "completed"
    assert service.pool.manager.scaled == [(row["bucket_id"], 0)]


@pytest.mark.asyncio
async def test_native_work_starting_during_final_check_aborts_retirement(service, monkeypatch):
    row = await submit(service, "alice", "race")
    await collected(service, row)
    adapter = await service.pool.client(row["bucket_id"])
    monkeypatch.setattr(adapter, "status", AsyncMock(side_effect=[{"busy": False}, {"busy": True}]))
    expire(service)
    await service.pool.sweep()
    assert not service.pool.manager.scaled
    bucket = service.db.get("bucket", row["bucket_id"])
    assert bucket["status"] == "running" and "native_idle_since" not in bucket


@pytest.mark.asyncio
async def test_workspace_sanitizer_collision_is_rejected(service):
    await submit(service, "a/b", "first")
    with pytest.raises(ValueError, match="collides"):
        await submit(service, "a-b", "second")


@pytest.mark.asyncio
async def test_failed_creation_releases_reservation(service):
    service.pool.manager.fail_start = True
    with pytest.raises(RuntimeError, match="Kubernetes"):
        await submit(service, "alice", "r")
    assert not service.db.records("binding")
    assert not any(service.pool.pins.values())
    assert not service.pool.reservations


async def test_restart_releases_only_abandoned_placements(service):
    register_bucket(service, "a")
    pending = await submit(service, "alice", "pending")
    identity = Identity(frontend_id="web", user_id="alice")
    orphan = service.pool.reserve(identity, "interrupted")
    moving = service.pool.reserve(identity, "moving")
    service.db.put("migration", moving["session_key"], {"source": "a", "target": moving["bucket_id"]})
    service.db.close()

    resumed = ControlService(service.config)
    try:
        assert not resumed.db.get("binding", orphan["session_key"])
        assert resumed.db.get("binding", moving["session_key"]) == moving
        assert resumed.db.get("binding", Submit.model_validate(pending["submit"]).session_key)
        assert resumed.db.binding_counts() == {"a": 1, moving["bucket_id"]: 1}
    finally:
        resumed.db.close()


async def test_warm_submission_and_cancel_only_visit_the_current_session(service, monkeypatch):
    register_bucket(service, "a")
    await submit(service, "alice", "first")
    await submit(service, "alice", "other", chat="other")
    monkeypatch.setattr(service.db, "pending_requests", Mock(side_effect=AssertionError("full scan")))
    writes = Mock(wraps=service.db.put)
    monkeypatch.setattr(service.db, "put", writes)
    await submit(service, "alice", "second")
    # Only activity, the new input and its admission change on a warm, bound session.
    assert [c.args[0] for c in writes.call_args_list] == ["bucket", "request", "request"]
    assert not service.pool.reservations
    command = await service.submit(
        "web", Inbound(user_id="alice", chat_id="chat", request_id="stop", content="/cancel")
    )
    assert command["status"] == "completed"
    for rid in ("first", "second"):
        assert service.db.get("request", rid)["status"] == "cancelled"
    assert not service.db.get("request", "other").get("result")
    assert [b["chat_id"] for b in service.pool.bindings("a")] == ["other"]


async def test_each_stable_assignment_probes_once_and_rechecks_changed_generation(service, monkeypatch):
    register_bucket(service, "a")
    manager = service.pool.manager
    adapter = await service.pool.client("a")
    endpoint = {"url": "http://a", "token": "test", "generation": "first"}
    for obj, method in [(manager, "exists"), (adapter, "ready")]:
        monkeypatch.setattr(obj, method, AsyncMock(wraps=getattr(obj, method)))
    monkeypatch.setattr(manager, "endpoint", AsyncMock(side_effect=lambda *_: endpoint.copy()))
    for i in (1, 2):
        await submit(service, "alice", f"r{i}")
        assert manager.exists.await_count == manager.endpoint.await_count == adapter.ready.await_count == i

    prepare = service.sessions.prepare

    async def replace_during_prepare(*args):
        sid = await prepare(*args)
        if endpoint["generation"] == "first":
            endpoint["generation"] = "replacement"
            service.pool._update_bucket("a", adapter=endpoint)
        return sid

    monkeypatch.setattr(service.sessions, "prepare", AsyncMock(side_effect=replace_during_prepare))
    row = await submit(service, "alice", "r3")
    assert service.sessions.prepare.await_count == 2
    assert manager.endpoint.await_count == adapter.ready.await_count == 4
    assert adapter.submissions.count(message_id(row)) == 1


async def test_pod_change_during_workspace_check_reprobes_before_preparing_session(service, monkeypatch):
    from container_up import bucket_scheduler

    register_bucket(service, "a")
    manager = service.pool.manager
    endpoint = {"url": "http://a", "token": "test", "generation": "first"}
    monkeypatch.setattr(manager, "endpoint", AsyncMock(side_effect=lambda *_: endpoint.copy()))
    file_io = bucket_scheduler.file_io

    async def replace_during_check(*args):
        await file_io(*args)
        endpoint["generation"] = "new"
        service.pool._update_bucket("a", adapter=endpoint)

    monkeypatch.setattr(bucket_scheduler, "file_io", replace_during_check)
    monkeypatch.setattr(service.sessions, "prepare", AsyncMock(wraps=service.sessions.prepare))
    row = await submit(service, "alice", "r")
    assert row["admitted"] and manager.endpoint.await_count == 2
    service.sessions.prepare.assert_awaited_once()


async def test_uncertain_admission_refreshes_original_endpoint_before_retry(service, monkeypatch):
    register_bucket(service, "a")
    adapter = await service.pool.client("a")
    post = adapter.submit

    async def lost_response(*args):
        await post(*args)
        raise httpx.ReadTimeout("acknowledgement lost")

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "submit", lost_response)
        row = await submit(service, "alice", "lost")
    assert not row.get("admitted")
    endpoint = {"url": "http://replacement", "token": "test", "generation": "new"}
    monkeypatch.setattr(service.pool.manager, "endpoint", AsyncMock(return_value=endpoint))
    await service._recover_request(row)
    assert service.db.get("bucket", "a")["adapter"] == endpoint
    assert service.db.get("request", "lost")["admitted"]
    assert adapter.submissions == [message_id(row)]  # Adapter already durably admitted it.


@pytest.mark.asyncio
async def test_missing_bucket_waits_for_old_writer_before_terminal(service):
    row = await submit(service, "alice", "r")
    second = await submit(service, "bob", "second")
    other = await submit(service, "carol", "other")
    assert row["bucket_id"] == second["bucket_id"] != other["bucket_id"]
    entered = asyncio.Event()
    leave = asyncio.Event()

    async def stopped(bucket):
        entered.set()
        await leave.wait()

    service.pool.manager.wait_stopped = stopped
    task = asyncio.create_task(service.pool.missing(row["bucket_id"]))
    await entered.wait()
    assert not service.db.get("request", "r").get("result")
    leave.set()
    await task
    for rid in ("r", "second"):
        assert service.db.get("request", rid)["result"]["error"] == "BUCKET_MISSING_EXECUTION_INTERRUPTED"
    assert not service.pool.bindings(row["bucket_id"])
    assert not service.db.get("request", "other").get("result")
    assert len(service.pool.bindings(other["bucket_id"])) == 1


@pytest.mark.asyncio
async def test_slow_creation_does_not_block_another_chat(service):
    manager = service.pool.manager
    original = manager.ensure
    entered = asyncio.Event()
    leave = asyncio.Event()

    async def ensure(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await leave.wait()
        await original(*args, **kwargs)

    manager.ensure = ensure
    service.config.bucket_pool.max_sessions_per_bucket = 1
    first = asyncio.create_task(submit(service, "alice", "one", chat="slow"))
    await entered.wait()
    second = await asyncio.wait_for(submit(service, "alice", "two", chat="fast"), 10)
    leave.set()
    one = await first
    assert one["bucket_id"] != second["bucket_id"]


@pytest.mark.asyncio
async def test_kubernetes_error_does_not_interrupt_execution(service):
    row = await submit(service, "alice", "r")
    service.pool.manager.exists = AsyncMock(side_effect=httpx.ConnectError("api down"))
    with pytest.raises(httpx.ConnectError):
        await service.pool.ready(row["bucket_id"])
    assert not service.db.get("request", "r").get("result")
    assert service.db.get("bucket", row["bucket_id"])["status"] == "running"
