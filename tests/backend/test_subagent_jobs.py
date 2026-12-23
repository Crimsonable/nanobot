"""Regression cases for request-scoped ownership and abandoned native jobs."""
from copy import deepcopy
from unittest.mock import AsyncMock, call

import httpx
import pytest
import pytest_asyncio
from adapter_harness import Harness, bucket_config

from agent_adapter.drivers.opencode.client import OpenCode
from agent_adapter.drivers.opencode.jobs import ORPHAN_GRACE_SECONDS, JobWatch
from agent_adapter.drivers.opencode.transport import messages

pytestmark = pytest.mark.driver
ROOT = "ses_contract"
CHILD = "ses_worker"


def user(rid, created=1101):
    return {"type": "user", "id": "msg_" + rid, "text": rid, "time": {"created": created},
            "metadata": {"managed": {"request_id": rid}}}


def job(child=CHILD, parent=ROOT, started=1101):
    return {"id": child, "kind": "subagent", "sessionID": parent, "childSessionID": child,
            "time": {"started": started}, "status": "running"}


@pytest_asyncio.fixture
async def run(tmp_path, monkeypatch):
    h = Harness(bucket_config(tmp_path), "opencode")
    clock = [1.0]
    monkeypatch.setattr("agent_adapter.drivers.opencode.jobs.monotonic", lambda: clock[0])
    try:
        await h.enqueue(deadline_at=None)
        await h.service.poll("r")
        h.answer(text="root output")
        n = h.native
        n.sessions[CHILD] = {**n.sessions[ROOT], "id": CHILD, "parentID": ROOT}
        n.history[CHILD] = [user("r")]
        n.jobs = [job()]
        n.interrupt = AsyncMock(side_effect=AssertionError("automatic interruption"))
        yield h, n, clock
    finally:
        await h.close()


async def test_foreign_work_neither_blocks_nor_leaks_into_current_stream(run):
    h, n, _ = run
    n.history[CHILD] = [user("other"), {**deepcopy(n.history[ROOT][1]), "id": "other-output",
        "content": [{"type": "text", "text": "unrelated reply"}]}]
    n.working.add(CHILD)
    n.inboxes[CHILD] = [{"id": "old", "payload": user("other")}]
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["content"] == "root output"
    assert "unrelated reply" not in str(h.service.events("r", 0))
    assert (await h.status())["busy"]
    assert not await n.idle(await n.tree(ROOT))
    n.interrupt.assert_not_called()


async def test_reused_child_old_notification_does_not_delay_later_input(run):
    h, n, _ = run
    n.jobs = [job(started=500)]
    n.history[CHILD].insert(0, user("first", 500))
    n.working.add(CHILD)
    assert not await h.service.poll("r")
    n.working.clear()
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["status"] == "completed"


async def test_restarted_worker_without_owner_fails_once_and_releases_bucket(run):
    h, n, clock = run
    n.job_watch.begin(n.jobs)
    assert not await h.service.poll("r")
    clock[0] += ORPHAN_GRACE_SECONDS - 1
    assert not await h.service.poll("r")
    clock[0] += 2
    assert await h.service.poll("r")
    result = h.service.snapshot("r")["result"]
    assert (result["status"], result["error"], result["partial"]) == (
        "failed", "NATIVE_SUBAGENT_INTERRUPTED", True)
    assert not (await h.status())["busy"]
    assert await h.service.poll("r")
    assert sum(f["event"] == "adapter.result" for f in h.service.events("r", 0)) == 1
    assert len(n.submissions) == 1
    n.interrupt.assert_not_called()


async def test_same_process_quiet_worker_never_expires_even_after_days(run):
    h, n, clock = run
    for _ in range(4):
        clock[0] += 86400
        assert not await h.service.poll("r")
        assert (await h.status())["busy"]
    n.jobs.clear()
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["status"] == "completed"


async def test_stable_orphan_checks_do_not_rewrite_the_same_checkpoint(run, monkeypatch):
    h, n, _ = run
    n.job_watch.begin(n.jobs)
    assert not await h.service.poll("r")

    def unexpected_commit(*args):
        pytest.fail("an unchanged observation tried to rewrite the request")

    monkeypatch.setattr(h.service, "_commit_poll", unexpected_commit)
    assert not await h.service.poll("r")


async def test_many_inherited_markers_share_one_grace_but_keep_independent_owners(run):
    h, n, clock = run
    n.jobs = []
    for i in range(25):
        sid = f"ses_worker_{i}"
        owner = "prior" if i < 11 else "r"
        n.sessions[sid] = {**n.sessions[CHILD], "id": sid}
        n.history[sid] = [user(owner)]
        n.jobs.append(job(sid))
    n.job_watch.begin(n.jobs)
    n.working.add("ses_worker_0")
    assert not await h.service.poll("r")
    assert len(n.job_watch.samples) == 14
    clock[0] += ORPHAN_GRACE_SECONDS + 1
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["error"] == "NATIVE_SUBAGENT_INTERRUPTED"
    assert await n.busy()
    n.working.clear()
    assert await n.busy()
    clock[0] += ORPHAN_GRACE_SECONDS + 1
    assert not await n.busy()
    n.interrupt.assert_not_called()


@pytest.mark.parametrize("activity", ["root", "child", "inbox", "form", "progress", "unreachable"])
async def test_loss_requires_repeated_positive_evidence_and_resets_on_activity(run, activity):
    h, n, clock = run
    n.job_watch.begin(n.jobs)
    assert not await h.service.poll("r")
    clock[0] += 86400
    if activity in ("root", "child"):
        n.working.add(ROOT if activity == "root" else CHILD)
    elif activity == "inbox":
        n.inboxes[CHILD] = [{"id": "child-queued"}]
    elif activity == "form":
        n.forms = AsyncMock(return_value=[{"id": "waiting"}])
    elif activity == "progress":
        n.history[CHILD].append(user("r", 1200))
    elif activity == "unreachable":
        n.forms = AsyncMock(side_effect=httpx.ReadTimeout("offline"))
        with pytest.raises(httpx.ReadTimeout):
            await h.service.poll("r")
    if activity != "unreachable":
        assert not await h.service.poll("r")
    n.forms = AsyncMock(return_value=[])
    n.working.clear()
    n.inboxes.clear()
    assert not await h.service.poll("r")
    assert h.service.snapshot("r")["result"] is None
    n.jobs.clear()
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["status"] == "completed"


async def test_terminal_child_with_unconsumed_running_marker_preserves_root_result(run):
    h, n, clock = run
    n.history[CHILD].append({"id": "idle", "type": "idle", "outcome": "succeeded",
                             "time": {"created": 1201}})
    assert not await h.service.poll("r")
    clock[0] += ORPHAN_GRACE_SECONDS + 1
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["status"] == "completed"
    assert not await n.busy()
    n.jobs = [job(started=1210)]
    assert await n.busy()
    clock[0] += 86400
    assert await n.busy()


@pytest.mark.parametrize("other", [{"id": "old"}, {"kind": "shell", "status": "running"},
                                   {"kind": "subagent", "status": "completed"}])
async def test_unverified_or_non_subagent_jobs_are_never_retired(run, other):
    h, n, clock = run
    n.jobs = [other]
    n.job_watch.begin(n.jobs)
    for _ in range(2):
        clock[0] += 86400
        assert not await h.service.poll("r")
        assert await n.busy()


async def test_child_wakes_during_final_check(run):
    h, n, clock = run
    n.job_watch.begin(n.jobs)
    assert not await h.service.poll("r")
    clock[0] += ORPHAN_GRACE_SECONDS + 1
    n._active = AsyncMock(side_effect=[{}, {CHILD: {}}])
    assert not await h.service.poll("r")


async def test_progress_during_last_job_read_invalidates_confirmation(run):
    h, n, clock = run
    n.job_watch.begin(n.jobs)
    assert not await h.service.poll("r")
    clock[0] += ORPHAN_GRACE_SECONDS + 1

    async def read_jobs(root):
        if n.list_jobs.await_count == 2:
            n.job_watch.reset({CHILD})
        return n.jobs

    n.list_jobs = AsyncMock(side_effect=read_jobs)
    assert not await h.service.poll("r")
    assert not await h.service.poll("r")


@pytest.mark.parametrize("inherited", [True, False])
async def test_only_a_pre_restart_marker_can_outlive_a_missing_child(run, inherited):
    h, n, clock = run
    if inherited:
        n.job_watch.begin(n.jobs)
    del n.sessions[CHILD]
    assert not await h.service.poll("r")
    clock[0] += 86400
    n.working.add(CHILD)
    assert not await h.service.poll("r")
    n.working.clear()
    assert not await h.service.poll("r")
    clock[0] += ORPHAN_GRACE_SECONDS + 1
    assert await h.service.poll("r") is inherited
    assert await n.busy() is not inherited
    if inherited:
        assert h.service.snapshot("r")["result"]["error"] == "NATIVE_SUBAGENT_INTERRUPTED"


async def test_failed_activity_probe_restarts_observation_window(run):
    h, n, clock = run
    n.job_watch.begin(n.jobs)
    assert not await h.service.poll("r")
    clock[0] += 86400
    n._active = AsyncMock(side_effect=[httpx.ReadTimeout("unreachable"), {}])
    with pytest.raises(httpx.ReadTimeout):
        await h.service.poll("r")
    assert not await h.service.poll("r")


async def test_child_failure_does_not_become_success_after_crash(run):
    h, n, clock = run
    n.job_watch.begin(n.jobs)
    n.history[CHILD].append({"id": "idle", "type": "idle", "outcome": "interrupted",
                             "time": {"created": 1201}})
    assert not await h.service.poll("r")
    clock[0] += ORPHAN_GRACE_SECONDS + 1
    assert await h.service.poll("r")
    assert h.service.snapshot("r")["result"]["error"] == "NATIVE_SUBAGENT_INTERRUPTED"


async def test_missing_root_input_does_not_time_out_while_child_is_active(run, monkeypatch):
    h, n, _ = run
    monkeypatch.setattr("agent_adapter.drivers.opencode.driver.INACTIVE_GRACE_SECONDS", 0)
    n.history[ROOT].clear()
    n.jobs.clear()
    n.working.add(CHILD)
    for _ in range(2):
        assert not await h.service.poll("r")
    assert h.service.snapshot("r")["result"] is None


async def test_cancel_rechecks_root_owner_if_successor_started_during_join(run):
    h, n, _ = run

    async def join(child):
        n.history[ROOT].append(user("next", 2000))

    n.interrupt = AsyncMock(side_effect=join)
    await OpenCode.cancel_input(n, h.service.record("r")["checkpoint"]["native"])
    n.interrupt.assert_awaited_once_with(CHILD)


async def test_cancellation_only_joins_children_of_this_input(run):
    h, n, _ = run
    n.interrupt = AsyncMock()
    for sid in ("foreign", "unknown"):
        n.sessions[sid] = {**n.sessions[CHILD], "id": sid}
    n.history["foreign"] = [user("prior")]
    n.history["unknown"] = []
    await OpenCode.cancel_input(n, h.service.record("r")["checkpoint"]["native"])
    assert n.interrupt.await_args_list == [call(CHILD), call(ROOT)]


async def test_owner_lookup_does_not_replay_previous_pages_of_tool_data():
    def page(req):
        if "cursor" not in req.url.params:
            return httpx.Response(200, json={"data": [{"type": "assistant", "id": "a",
                "time": {"created": 1500}}], "cursor": {"next": "older"}})
        return httpx.Response(200, json={"data": [{"type": "assistant", "id": "old",
            "time": {"created": 700}}, user("prior", 600), user("earlier", 500)]})
    async with httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(page)) as http:
        history = await messages(http, CHILD, since=1000, through_user=True)
        assert [m["id"] for m in history] == ["msg_prior", "a"]


async def test_restart_grace_does_not_carry_over_to_another_process(run):
    h, n, clock = run
    n.job_watch.begin(n.jobs)
    assert not await h.service.poll("r")
    clock[0] += 86400
    await h.restart_adapter()
    n.job_watch = JobWatch()
    n.job_watch.begin(n.jobs)
    assert not await h.service.poll("r")
