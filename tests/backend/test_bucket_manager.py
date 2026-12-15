import asyncio
import ssl
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_backend.config import load_frontends
from container_up.bucket_manager import BucketManager

EXAMPLE = Path(__file__).resolve().parents[2] / "deploy/environments/reference/common/frontends.json"
BUCKET = "opencode-bucket-web-test-0123456789ab"


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr("container_up.bucket_manager.asyncio.sleep", AsyncMock())
    return BucketManager(load_frontends(EXAMPLE).frontend("web-test").control_config())


@pytest.mark.parametrize("in_flight", [False, True])
async def test_kubernetes_connection_reuse_and_credential_rotation(manager, monkeypatch, tmp_path, in_flight):
    token, ca = tmp_path / "token", tmp_path / "ca.pem"
    manager.pool.token_file, manager.pool.ca_file = token, ca
    token.write_text("first-token")
    ca.write_text("first-ca")
    started, finish = asyncio.Event(), asyncio.Event()
    clients, requests = [], []
    make_client = httpx.AsyncClient

    async def handle(request):
        requests.append(request.headers["Authorization"])
        if request.url.path == "/slow":
            started.set()
            await finish.wait()
        return httpx.Response(200)

    def context(*, cadata):
        if cadata == "bad-ca":
            raise ValueError("unreadable CA")
        return cadata

    def client(*, base_url, verify, timeout, trust_env, limits):
        assert timeout == 30 and not trust_env
        assert limits.max_connections is None
        http = make_client(base_url=base_url, transport=httpx.MockTransport(handle))
        clients.append((verify, http))
        return http

    monkeypatch.setattr("container_up.bucket_manager.ssl.create_default_context", context)
    monkeypatch.setattr("container_up.bucket_manager.httpx.AsyncClient", client)
    await manager.request("GET", "/first")
    token.write_text("second-token")
    await manager.request("GET", "/second")
    assert len(clients) == 1 and requests == ["Bearer first-token", "Bearer second-token"]
    old = clients[0][1]
    if in_flight:
        slow = asyncio.create_task(manager.request("GET", "/slow"))
        await started.wait()
    try:
        ca.write_text("")
        with pytest.raises(ssl.SSLError, match="empty Kubernetes CA"):
            await manager.request("GET", "/empty")
        ca.write_text("bad-ca")
        with pytest.raises(ValueError, match="unreadable CA"):
            await manager.request("GET", "/invalid")
        assert len(requests) == 2 + int(in_flight)
        ca.write_text("second-ca")
        await manager.request("GET", "/rotated")
        assert [cert for cert, _ in clients] == ["first-ca", "second-ca"]
        assert old.is_closed == (not in_flight)
    finally:
        finish.set()
        if in_flight:
            await slow
        await manager.close()
    assert all(http.is_closed for _, http in clients)


def deployment(manager, version):
    body = manager.deployment(BUCKET, "web-test", password="test")
    body["metadata"]["resourceVersion"] = version
    return body


def scale(version):
    return {"metadata": {"resourceVersion": version}, "spec": {"replicas": 0}}


def script(manager, steps):
    pending = deque(steps)
    writes = []

    async def request(method, path, **kwargs):
        expected_method, suffix, status, body = pending.popleft()
        assert (method, path.endswith(suffix)) == (expected_method, True)
        if method == "PUT":
            writes.append(kwargs["json"])
        return httpx.Response(
            status, json=body, request=httpx.Request(method, "https://kubernetes" + path)
        )

    manager.request = request
    return pending, writes


@pytest.mark.asyncio
@pytest.mark.parametrize("create_conflict", [False, True])
async def test_cold_start_recovers_deployment_and_scale_conflicts(manager, create_conflict):
    steps = [
        ("GET", BUCKET, 404, {}),
        (
            "POST",
            "/deployments",
            409 if create_conflict else 201,
            {} if create_conflict else deployment(manager, "1"),
        ),
    ]
    if create_conflict:
        steps.append(("GET", BUCKET, 200, deployment(manager, "1")))
    steps += [
        ("PUT", BUCKET, 409, {}),
        ("GET", BUCKET, 200, deployment(manager, "2")),
        ("PUT", BUCKET, 200, {}),
        ("GET", "/scale", 200, scale("3")),
        ("PUT", "/scale", 409, {}),
        ("GET", "/scale", 200, scale("4")),
        ("PUT", "/scale", 200, {}),
    ]
    pending, writes = script(manager, steps)
    await manager.ensure(BUCKET, "web-test", password="test")
    assert not pending
    assert [w["metadata"]["resourceVersion"] for w in writes] == ["1", "2", "3", "4"]
    assert all(w["spec"]["replicas"] == 1 for w in writes)


@pytest.mark.asyncio
async def test_scale_down_conflict_still_waits_for_pod_exit(manager):
    pending, writes = script(
        manager,
        [
            ("GET", "/scale", 200, scale("1")),
            ("PUT", "/scale", 409, {}),
            ("GET", "/scale", 200, scale("2")),
            ("PUT", "/scale", 200, {}),
            ("GET", BUCKET, 200, {"status": {"replicas": 0}}),
            ("GET", "/pods", 200, {"items": [{"metadata": {"name": "terminating"}}]}),
            ("GET", BUCKET, 200, {"status": {"replicas": 0}}),
            ("GET", "/pods", 200, {"items": []}),
        ],
    )
    await manager.scale(BUCKET, 0)
    assert not pending
    assert [w["metadata"]["resourceVersion"] for w in writes] == ["1", "2"]
    assert all(w["spec"]["replicas"] == 0 for w in writes)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["ensure", "scale"])
@pytest.mark.parametrize("status", [403, 409, 500])
async def test_write_errors_propagate_with_bounded_conflict_retries(manager, operation, status):
    steps = []
    attempts = 5 if status == 409 else 1
    for i in range(attempts):
        suffix = BUCKET if operation == "ensure" else "/scale"
        body = deployment(manager, str(i)) if operation == "ensure" else scale(str(i))
        steps += [("GET", suffix, 200, body), ("PUT", suffix, status, {})]
    pending, writes = script(manager, steps)
    with pytest.raises(httpx.HTTPStatusError) as error:
        if operation == "ensure":
            await manager.ensure(BUCKET, "web-test", password="test")
        else:
            await manager.scale(BUCKET, 1)
    assert error.value.response.status_code == status
    assert not pending
    assert len(writes) == attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_owner", ["bucket", "frontend", "behavior", "owner", "missing_behavior", "missing_owner"])
async def test_retry_rechecks_deployment_ownership(manager, foreign_owner):
    changed = deployment(manager, "2")
    if foreign_owner == "bucket":
        changed["metadata"]["labels"]["bucket-id"] = "another-bucket"
    elif foreign_owner == "frontend":
        changed["metadata"]["annotations"]["opencode.io/frontend-id"] = "another-frontend"
    elif foreign_owner.startswith("missing_"):
        del changed["metadata"]["annotations"]["opencode.io/" + foreign_owner.removeprefix("missing_")]
    else:
        changed["metadata"]["annotations"]["opencode.io/" + foreign_owner] = "another-owner"
    pending, writes = script(
        manager,
        [
            ("GET", BUCKET, 200, deployment(manager, "1")),
            ("PUT", BUCKET, 409, {}),
            ("GET", BUCKET, 200, changed),
        ],
    )
    with pytest.raises(RuntimeError, match="not owned|another frontend|ownership mismatch"):
        await manager.ensure(BUCKET, "web-test", password="test")
    assert not pending
    assert len(writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("replicas", [0, 1])
async def test_missing_scale_after_conflict(manager, replicas):
    pending, _ = script(
        manager,
        [
            ("GET", "/scale", 200, scale("1")),
            ("PUT", "/scale", 409, {}),
            ("GET", "/scale", 404, {}),
        ],
    )
    if replicas == 0:
        await manager.scale(BUCKET, replicas)
    else:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await manager.scale(BUCKET, replicas)
        assert error.value.response.status_code == 404
    assert not pending


@pytest.mark.asyncio
async def test_missing_existing_deployment_is_not_recreated(manager):
    from container_up.bucket_manager import BucketMissingError

    pending, _ = script(manager, [("GET", BUCKET, 404, {})])
    with pytest.raises(BucketMissingError):
        await manager.ensure(BUCKET, "web-test", allow_create=False, password="test")
    assert not pending


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 404, 403, 500])
async def test_deployment_existence_distinguishes_absence_from_api_errors(manager, status):
    pending, _ = script(manager, [("GET", BUCKET, status, deployment(manager, "1"))])
    if status in {200, 404}:
        assert await manager.exists(BUCKET, "web-test") is (status == 200)
    else:
        with pytest.raises(httpx.HTTPStatusError):
            await manager.exists(BUCKET, "web-test")
    assert not pending
