"""Public workspace contracts against real CU/Gateway ASGI apps and a Linux filesystem."""

import asyncio
import ctypes
import errno
import hashlib
import io
import os
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from agent_backend.config import BucketSettings, ControlConfig, GatewaySettings
from agent_backend.journal import Journal
from agent_backend.models import Identity
from agent_backend.workspace_models import WorkspaceError, WorkspaceSettings
from agent_backend.workspace_storage import WorkspaceStorage, version
from channel_gateway.server import ControlClient, create_app
from container_up.server import create_app as control_app

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.name != "posix", reason="production file API requires Linux directory FDs"
    ),
]
BASE = "/api/v1/frontends/web/users/alice/workspace"
KEY = "workspace-test-key"


@pytest_asyncio.fixture
async def workspace(tmp_path):
    config = ControlConfig(
        state_root=tmp_path / "control",
        frontends={"web": {"provider": "web"}, "other": {"provider": "web"}},
        bucket_templates={
            f: BucketSettings(workspace_root=tmp_path / "workspaces") for f in ("web", "other")
        },
        workspace=WorkspaceSettings(api_key=KEY, cors_origins=["https://portal.test"]),
    )
    cu = control_app(config)
    remote = ControlClient(GatewaySettings())
    await remote.http.aclose()
    remote.http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cu), base_url="http://control"
    )
    app = create_app(config, GatewaySettings(state_root=tmp_path / "gateway"), control=remote)
    await app.state.service.workspace_jobs.start()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway",
        headers={"X-API-Key": KEY},
    ) as client:
        env = SimpleNamespace(
            client=client,
            app=app,
            cu=cu,
            config=config,
            root=tmp_path / "workspaces/web/alice",
            tmp=tmp_path,
        )
        yield env
    await app.state.service.workspace_jobs.close()
    await remote.close()
    await app.state.service.backend.close()
    app.state.service.db.close()
    cu.state.service.db.close()


async def ensure(env, base=BASE):
    response = await env.client.post(base + "/ensure")
    assert response.status_code == 200, response.text
    return response.json()


async def entries(env, parent="root", base=BASE, **params):
    response = await env.client.get(base + "/entries", params={"parent_id": parent, **params})
    assert response.status_code == 200, response.text
    return response.json()


async def batch(env, manifest, target="root", batch_id="batch", base=BASE):
    response = await env.client.post(
        base + "/uploads",
        json={"client_batch_id": batch_id, "target_directory_id": target, "entries": manifest},
    )
    assert response.status_code == 201, response.text
    return response.json()


def file_item(name="hello.txt", data=b"hello", client="f"):
    return {
        "client_item_id": client,
        "type": "file",
        "relative_path": name,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def directory_item(name, client="d"):
    return {"client_item_id": client, "type": "directory", "relative_path": name}


def item_url(upload, index=0, base=BASE):
    return f"{base}/uploads/{upload['upload_id']}/items/{upload['items'][index]['item_id']}/content"


async def upload_file(env, name="hello.txt", data=b"hello", batch_id="batch"):
    upload = await batch(env, [file_item(name, data)], batch_id=batch_id)
    response = await env.client.put(item_url(upload), content=data)
    assert response.status_code == 200, response.text
    return response.json()["items"][0]["entry"]


async def test_pre_chat_workspace_and_actual_directory_sizes(workspace):
    env = workspace
    first = await ensure(env)
    assert first == await ensure(env)
    assert first["root"]["size_bytes"] == 0
    assert "api_key" not in first["limits"]
    assert env.cu.state.service.db.records("bucket") == []
    assert env.cu.state.service.db.records("session") == []
    (env.root / "sub/deep").mkdir(parents=True)
    (env.root / "sub/a.txt").write_bytes(b"123")
    (env.root / "sub/deep/b.txt").write_bytes(b"4567")
    result = await entries(env)
    assert result["total"] == 1 and result["items"][0]["size_bytes"] == 7
    assert result["items"][0]["type"] == "directory"
    assert (await ensure(env))["root"]["size_bytes"] == 7


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/ensure"),
        ("GET", "/entries?parent_id=root"),
        ("GET", "/search?q=x"),
        ("POST", "/directories"),
        ("PATCH", "/entries/root"),
        ("DELETE", "/entries/root?version=v"),
        ("POST", "/uploads"),
        ("GET", "/uploads/x"),
        ("PUT", "/uploads/x/items/y/content"),
        ("POST", "/uploads/x/items/y/retry"),
        ("GET", "/entries/root/content"),
        ("POST", "/archives"),
        ("GET", "/archives/x"),
        ("GET", "/archives/x/content"),
    ],
)
async def test_every_endpoint_requires_key(workspace, method, path):
    result = await workspace.client.request(method, BASE + path, headers={"X-API-Key": "wrong"})
    assert result.status_code == 401, result.text
    assert result.json()["error"]["code"] == "INVALID_API_KEY"


async def test_frontend_user_isolation_and_sanitized_name_collision(workspace):
    env = workspace
    await ensure(env)
    entry = await upload_file(env)
    other_frontend = BASE.replace("/frontends/web/", "/frontends/other/")
    other_user = BASE.replace("/users/alice/", "/users/bob/")
    for base in (other_frontend, other_user):
        await ensure(env, base)
        assert (await entries(env, base=base))["total"] == 0
        assert (
            await env.client.get(base + f"/entries/{entry['entry_id']}/content")
        ).status_code == 404
    assert (
        await env.client.post(BASE.replace("/web/", "/unknown/") + "/ensure")
    ).status_code == 404
    await ensure(env, BASE.replace("/alice/", "/a%3Ab/"))
    collision = await env.client.post(BASE.replace("/alice/", "/a-b/") + "/ensure")
    assert collision.status_code == 400


async def test_folder_upload_empty_dirs_progress_and_retry(workspace):
    env = workspace
    await ensure(env)
    upload = await batch(
        env,
        [directory_item("资料"), directory_item("资料/空", "empty"), file_item("资料/说明.txt")],
    )
    assert upload["completed_items"] == 2
    bad = await env.client.put(item_url(upload, 2), content=b"bad")
    assert bad.status_code == 409
    status = (await env.client.get(BASE + "/uploads/" + upload["upload_id"])).json()
    assert status["status"] == "partial_success" and status["failed_items"] == 1
    assert not (env.root / "资料/说明.txt").exists()
    good = await env.client.put(item_url(upload, 2), content=b"hello")
    assert good.status_code == 200, good.text
    assert good.json()["status"] == "succeeded"
    assert good.json()["received_bytes"] == 5 and good.json()["completed_files"] == 1
    assert (env.root / "资料/空").is_dir()
    assert (env.root / "资料/说明.txt").read_bytes() == b"hello"
    assert (await env.client.put(item_url(upload, 2), content=b"hello")).status_code == 200
    assert (await env.client.put(item_url(upload, 2), content=b"other")).status_code == 409
    assert (env.root / "资料/说明.txt").read_bytes() == b"hello"


async def test_batch_conflict_partial_success_and_no_overwrite(workspace):
    env = workspace
    await ensure(env)
    (env.root / "taken.txt").write_bytes(b"original")
    manifest = [file_item("taken.txt"), file_item("free.txt", client="free")]
    upload = await batch(env, manifest)
    assert upload["items"][0]["error"]["code"] == "NAME_CONFLICT"
    assert (await batch(env, manifest))["upload_id"] == upload["upload_id"]
    result = await env.client.post(
        BASE + "/uploads",
        json={
            "client_batch_id": "batch",
            "target_directory_id": "root",
            "entries": [file_item("different")],
        },
    )
    assert result.status_code == 409
    assert (await env.client.put(item_url(upload, 1), content=b"hello")).status_code == 200
    assert (await env.client.put(item_url(upload), content=b"hello")).status_code == 409
    assert (env.root / "taken.txt").read_bytes() == b"original"
    assert not list((env.tmp / ".workspace-transfer").rglob("*.part"))


@pytest.mark.parametrize("path", ["../escape", "/absolute", "a/../b", "a\\b", "a//b", "a/./b"])
async def test_upload_rejects_invalid_paths(workspace, path):
    await ensure(workspace)
    response = await workspace.client.post(
        BASE + "/uploads",
        json={
            "client_batch_id": "bad",
            "target_directory_id": "root",
            "entries": [file_item(path)],
        },
    )
    assert response.status_code == 400


async def test_invalid_target_never_falls_back_and_agent_collision(workspace):
    env = workspace
    await ensure(env)
    folder = (
        await env.client.post(BASE + "/directories", json={"parent_id": "root", "name": "dest"})
    ).json()
    upload = await batch(env, [file_item()], target=folder["entry_id"])
    (env.root / "dest").rename(env.root / "old")
    (env.root / "dest").mkdir()
    response = await env.client.put(item_url(upload), content=b"hello")
    assert response.status_code == 409
    assert not (env.root / "hello.txt").exists() and not (env.root / "dest/hello.txt").exists()
    second = await batch(env, [file_item()], batch_id="collision")
    (env.root / "hello.txt").write_bytes(b"agent")
    assert (await env.client.put(item_url(second), content=b"hello")).status_code == 409
    assert (env.root / "hello.txt").read_bytes() == b"agent"


async def test_download_preview_range_head_empty_and_cors(workspace):
    env = workspace
    await ensure(env)
    item = await upload_file(env, "中文.txt", b"0123456789")
    url = BASE + "/entries/" + item["entry_id"] + "/content"
    response = await env.client.get(
        url, params={"disposition": "inline"}, headers={"Origin": "https://portal.test"}
    )
    assert response.content == b"0123456789"
    assert "UTF-8''%E4%B8%AD%E6%96%87.txt" in response.headers["content-disposition"]
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["access-control-allow-origin"] == "https://portal.test"
    partial = await env.client.get(url, headers={"Range": "bytes=2-4"})
    assert partial.status_code == 206 and partial.content == b"234"
    assert partial.headers["content-range"] == "bytes 2-4/10"
    assert (await env.client.get(url, headers={"Range": "bytes=-2"})).content == b"89"
    assert (await env.client.get(url, headers={"Range": "bytes=50-"})).status_code == 416
    head = await env.client.head(url)
    assert head.content == b"" and head.headers["content-length"] == "10"
    assert (
        await env.client.get(url, headers={"If-None-Match": head.headers["etag"]})
    ).status_code == 304
    empty = await upload_file(env, "empty.txt", b"", "empty")
    assert (
        await env.client.get(BASE + "/entries/" + empty["entry_id"] + "/content")
    ).content == b""


async def test_listing_search_pagination_rename_and_delete(workspace):
    env = workspace
    await ensure(env)
    (env.root / "hidden/deep").mkdir(parents=True)
    (env.root / "hidden/deep/needle.txt").write_bytes(b"abc")
    item = await upload_file(env, "needle-top.txt")
    found = await env.client.get(BASE + "/search", params={"q": "NEEDLE", "page_size": 1})
    page = found.json()
    assert page["total"] == 2 and page["has_more"]
    second = await env.client.get(
        BASE + "/search", params={"q": "NEEDLE", "page_size": 1, "cursor": page["next_cursor"]}
    )
    assert second.status_code == 200 and second.json()["items"][0] != page["items"][0]
    rename = await env.client.patch(
        BASE + "/entries/" + item["entry_id"],
        json={"new_name": "renamed.txt", "version": item["version"]},
    )
    assert rename.status_code == 200, rename.text
    assert (
        await env.client.get(BASE + "/entries/" + item["entry_id"] + "/content")
    ).status_code == 404
    stale = await env.client.get(
        BASE + "/search", params={"q": "NEEDLE", "cursor": page["next_cursor"]}
    )
    assert stale.status_code == 409
    folder = next(i for i in (await entries(env))["items"] if i["name"] == "hidden")
    deleted = await env.client.delete(
        BASE + "/entries/" + folder["entry_id"], params={"version": folder["version"]}
    )
    assert deleted.status_code == 200 and deleted.json()["deleted_entries"] == 3
    assert (await env.client.get(BASE + "/search", params={"q": "needle"})).json()["total"] == 0
    assert (
        await env.client.delete(BASE + "/entries/root", params={"version": "v"})
    ).status_code == 403
    assert (
        await env.client.patch(BASE + "/entries/root", json={"new_name": "bad", "version": "v"})
    ).status_code == 403


async def test_permissions_apply_without_starting_agent(workspace):
    env = workspace
    await ensure(env)
    policy = env.tmp / "permissions.yaml"
    env.config.bucket_templates["web"].permissions_file = policy
    policy.write_text("defaults:\n  filesystem:\n    workspace: read_only\n")
    assert (
        await env.client.get(BASE + "/entries", params={"parent_id": "root"})
    ).status_code == 200
    assert (
        await env.client.post(BASE + "/directories", json={"parent_id": "root", "name": "no"})
    ).status_code == 403
    policy.write_text("defaults:\n  filesystem:\n    workspace: none\n")
    assert (await env.client.post(BASE + "/ensure")).status_code == 403
    assert (
        await env.client.get(BASE + "/entries", params={"parent_id": "root"})
    ).status_code == 403


async def test_zip_preserves_structure_empty_directories_and_limits(workspace):
    env = workspace
    await ensure(env)
    (env.root / "资料/空/更空").mkdir(parents=True)
    (env.root / "资料/a.txt").write_bytes(b"hello")
    folder = (await entries(env))["items"][0]
    created = await env.client.post(BASE + "/archives", json={"directory_id": folder["entry_id"]})
    assert created.status_code == 202, created.text
    archive_id = created.json()["archive_id"]
    await asyncio.gather(*list(env.app.state.service.workspace_jobs.tasks.values()))
    row = (await env.client.get(BASE + "/archives/" + archive_id)).json()
    assert row["status"] == "succeeded", row
    response = await env.client.get(BASE + "/archives/" + archive_id + "/content")
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert set(archive.namelist()) == {"资料/", "资料/空/", "资料/空/更空/", "资料/a.txt"}
        assert archive.read("资料/a.txt") == b"hello"
    other = BASE.replace("/alice/", "/bob/")
    await ensure(env, other)
    assert (await env.client.get(other + "/archives/" + archive_id)).status_code == 404
    env.config.workspace.archive_bytes = 4
    excessive = await env.client.post(BASE + "/archives", json={"directory_id": folder["entry_id"]})
    assert excessive.status_code == 413
    assert excessive.json()["error"]["size_bytes"] == 5


async def test_symlinks_hardlinks_and_fifo_are_not_read(workspace):
    env = workspace
    await ensure(env)
    outside = env.tmp / "private.txt"
    outside.write_bytes(b"secret")
    fs = WorkspaceStorage(env.root, Identity(frontend_id="web", user_id="alice").identity_id)
    for kind in ("symlink", "hardlink", "fifo"):
        target = env.root / "unsafe"
        if kind == "symlink":
            target.symlink_to(outside)
        elif kind == "hardlink":
            os.link(outside, target)
        else:
            os.mkfifo(target)
        response = await env.client.get(BASE + "/entries/" + fs.entry_id("unsafe") + "/content")
        assert response.status_code == 403, response.text
        assert (
            await env.client.get(BASE + "/entries", params={"parent_id": "root"})
        ).status_code == 403
        target.unlink()
    assert outside.read_bytes() == b"secret"


async def test_upload_recovery_after_atomic_commit_and_cleanup(workspace):
    env = workspace
    await ensure(env)
    upload = await batch(env, [file_item()])
    gw = env.app.state.service
    identity = Identity(frontend_id="web", user_id="alice")
    item = upload["items"][0]
    temp = gw.workspaces.spool(identity) / (item["item_id"] + ".part")
    temp.write_bytes(b"hello")
    os.link(temp, env.root / "hello.txt")
    gw.workspaces.update_item(
        upload["upload_id"],
        item["item_id"],
        status="committing",
        _sha256=hashlib.sha256(b"hello").hexdigest(),
        received_bytes=5,
        _staged_identity=[temp.stat().st_dev, temp.stat().st_ino],
    )
    gw.db.close()
    gw.db = Journal(env.tmp / "gateway/gateway.sqlite")
    await gw.workspace_jobs.recover()
    result = (await env.client.get(BASE + "/uploads/" + upload["upload_id"])).json()
    assert result["status"] == "succeeded"
    assert not temp.exists() and (env.root / "hello.txt").stat().st_nlink == 1
    row = gw.db.get("workspace_upload", upload["upload_id"])
    row["expires_at"] = time.time() - 1
    gw.db.put("workspace_upload", upload["upload_id"], row)
    assert (await env.client.get(BASE + "/uploads/" + upload["upload_id"])).status_code == 410
    await gw.workspace_jobs.cleanup()
    assert gw.db.get("workspace_upload", upload["upload_id"]) is None
    assert (env.root / "hello.txt").read_bytes() == b"hello"


async def test_directory_version_conflict_and_rename_collision(workspace):
    env = workspace
    await ensure(env)
    first = await upload_file(env)
    await upload_file(env, "taken", batch_id="second")
    url = BASE + "/entries/" + first["entry_id"]
    conflict = await env.client.patch(url, json={"new_name": "taken", "version": first["version"]})
    assert conflict.status_code == 409
    (env.root / "hello.txt").write_bytes(b"agent edit")
    conflict = await env.client.delete(url, params={"version": first["version"]})
    assert conflict.status_code == 409
    assert (env.root / "hello.txt").read_bytes() == b"agent edit"


async def test_limits_and_scope_on_upload_task(workspace):
    env = workspace
    await ensure(env)
    upload = await batch(env, [file_item()])
    other = BASE.replace("/frontends/web/", "/frontends/other/")
    await ensure(env, other)
    assert (await env.client.get(other + "/uploads/" + upload["upload_id"])).status_code == 404
    assert (await env.client.put(item_url(upload, base=other), content=b"hello")).status_code == 404
    env.config.workspace.file_bytes = 3
    response = await env.client.post(
        BASE + "/uploads",
        json={"client_batch_id": "large", "target_directory_id": "root", "entries": [file_item()]},
    )
    assert response.status_code == 413


async def test_progress_while_uploading_and_target_deleted(workspace):
    env = workspace
    await ensure(env)
    folder = (
        await env.client.post(BASE + "/directories", json={"parent_id": "root", "name": "target"})
    ).json()
    upload = await batch(env, [file_item()], target=folder["entry_id"])
    entered, leave = asyncio.Event(), asyncio.Event()

    async def data():
        yield b"he"
        entered.set()
        await leave.wait()
        yield b"llo"

    task = asyncio.create_task(env.client.put(item_url(upload), content=data()))
    await entered.wait()
    row = (await env.client.get(BASE + "/uploads/" + upload["upload_id"])).json()
    assert row["items"][0]["status"] == "receiving" and row["received_bytes"] == 2
    assert not (env.root / "target/hello.txt").exists()
    current = version((env.root / "target").stat())
    deleted = await env.client.delete(
        BASE + "/entries/" + folder["entry_id"], params={"version": current}
    )
    assert deleted.status_code == 200
    leave.set()
    response = await task
    assert response.status_code == 404
    assert not (env.root / "hello.txt").exists()


async def test_failed_empty_directory_and_descendant_can_retry(workspace, monkeypatch):
    env = workspace
    await ensure(env)
    original = WorkspaceStorage.mkdir

    def fail_empty(storage, rel):
        if rel == "folder/empty":
            raise WorkspaceError("STORAGE_ERROR", "temporary failure", 503, retryable=True)
        return original(storage, rel)

    monkeypatch.setattr(WorkspaceStorage, "mkdir", fail_empty)
    upload = await batch(
        env,
        [
            directory_item("folder"),
            directory_item("folder/empty", "e"),
            file_item("folder/empty/file"),
        ],
    )
    assert upload["failed_items"] == 2
    monkeypatch.setattr(WorkspaceStorage, "mkdir", original)
    for index in (1, 2):
        retry = item_url(upload, index).removesuffix("content") + "retry"
        result = await env.client.post(retry)
        assert result.status_code == 200, result.text
    result = await env.client.put(item_url(upload, 2), content=b"hello")
    assert result.status_code == 200 and result.json()["status"] == "succeeded"


async def test_nfs_rename_fallback_preserves_tree_and_never_overwrites(workspace, monkeypatch):
    env = workspace
    await ensure(env)
    (env.root / "old/empty/deep").mkdir(parents=True)
    (env.root / "old/a").write_bytes(b"contents")
    folder = (await entries(env))["items"][0]

    def unsupported(*args):
        ctypes.set_errno(errno.EOPNOTSUPP)
        return -1

    monkeypatch.setattr(
        ctypes, "CDLL", lambda *args, **kwargs: SimpleNamespace(renameat2=unsupported)
    )
    response = await env.client.patch(
        BASE + "/entries/" + folder["entry_id"],
        json={"new_name": "new", "version": folder["version"]},
    )
    assert response.status_code == 200, response.text
    assert (env.root / "new/a").read_bytes() == b"contents"
    assert (env.root / "new/empty/deep").is_dir()
    assert not (env.root / "old").exists()
    assert (env.root / "new/a").stat().st_nlink == 1
    (env.root / "taken").mkdir()
    current = response.json()
    response = await env.client.patch(
        BASE + "/entries/" + current["entry_id"],
        json={"new_name": "taken", "version": current["version"]},
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "NAME_CONFLICT"
    assert (env.root / "new/a").read_bytes() == b"contents"


async def test_commit_state_is_observable_and_success_waits_for_commit(workspace, monkeypatch):
    import threading

    env = workspace
    await ensure(env)
    upload = await batch(env, [file_item()])
    entered, finish = threading.Event(), threading.Event()
    original = WorkspaceStorage.commit

    def delayed(storage, *args):
        entered.set()
        assert finish.wait(10)
        return original(storage, *args)

    monkeypatch.setattr(WorkspaceStorage, "commit", delayed)
    task = asyncio.create_task(env.client.put(item_url(upload), content=b"hello"))
    assert await asyncio.to_thread(entered.wait, 10)
    try:
        row = (await env.client.get(BASE + "/uploads/" + upload["upload_id"])).json()
        assert row["items"][0]["status"] == "committing"
        assert row["completed_files"] == 0 and not (env.root / "hello.txt").exists()
    finally:
        finish.set()
    result = await task
    assert result.status_code == 200 and result.json()["status"] == "succeeded"


async def test_symlink_swap_between_check_and_open_cannot_escape(workspace, monkeypatch):
    env = workspace
    await ensure(env)
    (env.root / "sub").mkdir()
    (env.root / "sub/file").write_bytes(b"own")
    outside = env.tmp / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"secret")
    original = os.open
    replaced = False

    def swap(path, flags, *args, **kwargs):
        nonlocal replaced
        if path == "sub" and not replaced:
            replaced = True
            (env.root / "sub").rename(env.root / "saved")
            (env.root / "sub").symlink_to(outside, target_is_directory=True)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    fs = WorkspaceStorage(env.root, Identity(frontend_id="web", user_id="alice").identity_id)
    response = await env.client.get(BASE + "/entries/" + fs.entry_id("sub/file") + "/content")
    assert response.status_code == 403 and b"secret" not in response.content


async def test_upload_recovery_does_not_claim_unrelated_same_content(workspace):
    env = workspace
    await ensure(env)
    upload = await batch(env, [file_item()])
    gw = env.app.state.service
    identity = Identity(frontend_id="web", user_id="alice")
    item_id = upload["items"][0]["item_id"]
    temporary = gw.workspaces.spool(identity) / (item_id + ".part")
    temporary.write_bytes(b"hello")
    (env.root / "hello.txt").write_bytes(b"hello")
    gw.workspaces.update_item(
        upload["upload_id"],
        item_id,
        status="committing",
        _sha256=hashlib.sha256(b"hello").hexdigest(),
        _staged_identity=[temporary.stat().st_dev, temporary.stat().st_ino],
    )
    await gw.workspace_jobs.recover()
    result = (await env.client.get(BASE + "/uploads/" + upload["upload_id"])).json()
    assert result["items"][0]["status"] == "failed"
    assert (env.root / "hello.txt").read_bytes() == b"hello"


async def test_archive_restart_and_expiration_clean_spool(workspace):
    env = workspace
    await ensure(env)
    (env.root / "empty").mkdir()
    gw = env.app.state.service
    schedule = gw.workspace_jobs.schedule
    gw.workspace_jobs.schedule = lambda key: None
    response = await env.client.post(BASE + "/archives", json={"directory_id": "root"})
    assert response.status_code == 202
    key = response.json()["archive_id"]
    gw.workspace_jobs.schedule = schedule
    await gw.workspace_jobs.recover()
    await asyncio.gather(*list(gw.workspace_jobs.tasks.values()))
    row = gw.db.get("workspace_archive", key)
    assert row["status"] == "succeeded"
    path = Path(row["_path"])
    assert path.exists()
    row["expires_at"] = time.time() - 1
    gw.db.put("workspace_archive", key, row)
    await gw.workspace_jobs.cleanup()
    assert not path.exists() and gw.db.get("workspace_spool", key) is None


async def test_service_key_configuration_and_gateway_mounts():
    import yaml

    from agent_backend.config import load_frontends

    root = Path(__file__).resolve().parents[2]
    for config in ("deploy/environments/reference/common/frontends.json", "deploy/environments/formal/common/frontends.json.sample"):
        loaded = load_frontends(root / config).control_config()
        assert loaded.workspace.api_key.get_secret_value()
    for manifest in ("deploy/environments/reference/k8s/backend.yaml", "deploy/environments/formal/k8s/backend.yaml"):
        deployment = next(
            d
            for d in yaml.safe_load_all((root / manifest).read_text())
            if d["kind"] == "Deployment"
        )
        gateway = next(
            c
            for c in deployment["spec"]["template"]["spec"]["containers"]
            if c["name"] == "gateway"
        )
        assert any(
            m["name"] == "workspace"
            and m["mountPath"] == "/mnt/env"
            and not m.get("readOnly", False)
            for m in gateway["volumeMounts"]
        )


async def test_openapi_scopes_every_workspace_route_and_describes_key(workspace):
    schema = workspace.app.openapi()
    operations = []
    for path, methods in schema["paths"].items():
        if "/workspace/" not in path:
            continue
        assert "{frontend_id}" in path and "{user_id}" in path
        for operation in methods.values():
            operations.append(operation["operationId"])
            assert operation["security"] == [{"APIKeyHeader": []}]
    assert len(operations) == 14 and len(set(operations)) == len(operations)
    assert schema["components"]["securitySchemes"]["APIKeyHeader"] == {
        "type": "apiKey",
        "in": "header",
        "name": "X-API-Key",
    }
