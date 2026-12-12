"""Blocking filesystem calls must not hold the service loop or race its journal."""
import asyncio
import threading
from pathlib import Path

import pytest
from support import LocalControl

from agent_backend.config import ControlConfig
from agent_backend.file_io import file_io
from agent_backend.models import Identity
from agent_backend.protocol import Resources
from agent_backend.request_model import RequestModel, RequestModelStore
from container_up import workspace_registry


class BlockedIO:
    """Hold a worker until the test releases it, with a timeout to fail closed."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.release = threading.Event()

    def wait(self):
        assert threading.current_thread() is not threading.main_thread()
        self.loop.call_soon_threadsafe(self.entered.set)
        assert self.release.wait(5)


async def test_slow_workspace_does_not_hold_transaction_capacity_or_other_submissions(tmp_path, monkeypatch):
    cu = LocalControl(ControlConfig(state_root=tmp_path, frontends={"web": {"provider": "web"}}))
    blocked = BlockedIO()
    prepare = workspace_registry.prepare_directory

    def slow(path):
        if path.name == "slow":
            blocked.wait()
        prepare(path)

    monkeypatch.setattr(workspace_registry, "prepare_directory", slow)
    task = asyncio.create_task(cu.submit("web", {"user_id": "slow", "content": "hello"}))
    try:
        await asyncio.wait_for(blocked.entered.wait(), 2)
        assert not cu.service.db.db.in_transaction
        assert not cu.service.db.records("binding")
        fast = await asyncio.wait_for(cu.submit("web", {"user_id": "fast", "content": "hello"}), 3)
        assert fast["admitted"] and not task.done()
    finally:
        blocked.release.set()
        try:
            assert (await task)["admitted"]
        finally:
            await cu.close()


async def test_first_workspace_claim_rechecks_sanitized_path_after_await(tmp_path, monkeypatch):
    cu = LocalControl(ControlConfig(state_root=tmp_path, frontends={"web": {"provider": "web"}}))
    service = cu.service
    users = [Identity(frontend_id="web", user_id=user) for user in ("a/b", "a-b")]
    prepare = workspace_registry.prepare_directory
    both = threading.Barrier(2, timeout=5)

    def race(path):
        both.wait()
        prepare(path)

    monkeypatch.setattr(workspace_registry, "prepare_directory", race)
    try:
        results = await asyncio.gather(*(
            workspace_registry.ensure_workspace(service.config, service.db, user) for user in users
        ), return_exceptions=True)
        winner, = [r for r in results if isinstance(r, dict)]
        error, = [r for r in results if isinstance(r, ValueError)]
        assert "collides" in str(error)
        assert service.db.records("workspace_owner") == [{"identity_id": winner["workspace_id"]}]
    finally:
        await cu.close()


async def test_cancellation_waits_for_writer_before_releasing_lock():
    blocked = BlockedIO()
    lock = asyncio.Lock()

    async def write():
        async with lock:
            await file_io(blocked.wait)

    task = asyncio.create_task(write())
    try:
        await asyncio.wait_for(blocked.entered.wait(), 2)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert lock.locked() and not task.done()
    finally:
        blocked.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lock.locked()


async def test_model_store_concurrent_first_writes_keep_one_key_and_one_value_per_id(tmp_path):
    store = RequestModelStore(tmp_path)
    model = RequestModel(provider="openai", baseURL="http://localhost", apiKey="local", model="a")
    other = model.model_copy(update={"model": "b"})
    first, second, conflict = await asyncio.gather(
        store.save_async("r1", model), store.save_async("r2", other),
        store.save_async("r1", other), return_exceptions=True,
    )
    assert isinstance(conflict, ValueError) and "cannot change" in str(conflict)
    reopened = RequestModelStore(tmp_path)
    assert reopened.load(first) == model and reopened.load(second) == other


async def test_slow_resource_refresh_cannot_overwrite_new_override(adapter, monkeypatch):
    blocked = BlockedIO()
    path = adapter.config.adapter.resources_file
    path.write_text('{"skills":["disk"]}', encoding="utf-8")
    read = Path.read_bytes

    def slow(current):
        if current == path:
            blocked.wait()
        return read(current)

    monkeypatch.setattr(Path, "read_bytes", slow)
    refresh = asyncio.create_task(adapter.service.configure())
    await asyncio.wait_for(blocked.entered.wait(), 2)
    override = Resources(skills=["override"])
    update = asyncio.create_task(adapter.service.configure(override))
    try:
        await asyncio.sleep(0)
        assert not update.done()
        assert not adapter.service.db.db.in_transaction
    finally:
        blocked.release.set()
    await asyncio.gather(refresh, update)
    assert adapter.driver.resources == await adapter.service.desired_resources() == override
