import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_backend.config import load_frontends
from container_up.__main__ import main as control_main
from container_up.bucket_manager import BucketManager

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "deploy/environments/reference/common/frontends.json"


@pytest.fixture
def registry(tmp_path):
    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    other = json.loads(json.dumps(raw["frontends"][0]))
    other["frontend_id"] = "web-other"
    raw["frontends"].append(other)
    path = tmp_path / "frontends.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_cu_entrypoint_starts_only_control_with_all_frontends(registry, monkeypatch):
    import uvicorn

    import container_up.server

    captured = {}
    app = object()

    def create_app(config):
        captured["config"] = config
        return app

    monkeypatch.setattr(container_up.server, "create_app", create_app)
    monkeypatch.setattr(
        uvicorn, "run", lambda application, **kwargs: captured.update(app=application, **kwargs)
    )
    control_main(["--config", str(registry)])
    assert captured["app"] is app
    assert set(captured["config"].frontends) == {"web-test", "web-other"}
    assert captured["config"].frontend_config_path == Path("/mnt/common/frontends.json")
    assert captured["port"] == captured["config"].port


def test_gateway_entrypoint_uses_internal_defaults(registry, monkeypatch):
    import uvicorn

    import channel_gateway.server
    from channel_gateway.__main__ import main

    raw = json.loads(registry.read_text(encoding="utf-8"))
    assert "gateway" not in raw
    assert "port" not in raw["control"]
    captured = {}
    app = object()

    def create_app(config, settings):
        captured.update(config=config, settings=settings)
        return app

    monkeypatch.setattr(channel_gateway.server, "create_app", create_app)
    monkeypatch.setattr(
        uvicorn, "run", lambda application, **kwargs: captured.update(app=application, **kwargs)
    )
    main(["--config", str(registry)])
    assert captured["app"] is app
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 8000
    assert captured["config"].port == 8001
    assert captured["settings"].control_url == "http://127.0.0.1:8001"
    assert captured["settings"].state_root == Path("/data/gateway")
    assert set(captured["config"].frontends) == {"web-test", "web-other"}
    assert "gateway" not in load_frontends(registry).model_dump()


def test_check_command_validates_every_frontend_and_exits(registry):
    command = [sys.executable, "-m", "container_up", "--check-config", "--config", str(registry)]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "Configuration schema valid" in result.stdout
    # A bad runtime path in the second frontend must also be rejected by the check.
    raw = json.loads(registry.read_text(encoding="utf-8"))
    raw["frontends"][1]["bucket"]["adapter"] = {
        "resources_file": "/mnt/common/web-test/config/agent-resources.json"
    }
    registry.write_text(json.dumps(raw), encoding="utf-8")
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert "must belong to this frontend" in result.stderr


def test_pod_entry_starts_adapter_and_exposes_only_protocol_port():
    config = load_frontends(EXAMPLE).control_config()
    workload = BucketManager(config).deployment("opencode-bucket-web-test-0123456789ab", "web-test", "test")
    container = workload["spec"]["template"]["spec"]["containers"][0]
    assert container["command"] == ["python", "-m", "agent_adapter"]
    assert len(workload["spec"]["template"]["spec"]["containers"]) == 1
    assert container["args"] == []
    assert container["readinessProbe"]["httpGet"]["path"] == "/v1/health"
    env = {v["name"]: v["value"] for v in container["env"]}
    assert env["ADAPTER_TOKEN"] == "test"
    assert json.loads(env["MANAGED_BUCKET"])["frontend_id"] == "web-test"
    assert not any("RPC" in key for key in env)


def test_frontend_probe_settings_are_scoped_to_the_selected_bucket(registry):
    raw = json.loads(registry.read_text(encoding="utf-8"))
    raw["control"].setdefault("bucket_pool", {})["frontend_probes"] = {
        "web-test": {"timeout_seconds": 5, "liveness_failure_threshold": 6}
    }
    registry.write_text(json.dumps(raw), encoding="utf-8")
    manager = BucketManager(load_frontends(registry).control_config())

    def container(frontend):
        spec = manager.deployment(f"opencode-bucket-{frontend}-0123456789ab", frontend, "test")
        return spec["spec"]["template"]["spec"]["containers"][0]

    selected, other = container("web-test"), container("web-other")
    for name in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert selected[name]["timeoutSeconds"] == 5
        assert selected[name]["httpGet"] == other[name]["httpGet"]
        assert "timeoutSeconds" not in other[name]
    assert selected["livenessProbe"]["failureThreshold"] == 6
    assert "failureThreshold" not in other["livenessProbe"]
    assert "failureThreshold" not in selected["readinessProbe"]
    assert selected["startupProbe"]["failureThreshold"] == other["startupProbe"]["failureThreshold"]


@pytest.mark.parametrize("setting", ["timeout_seconds", "liveness_failure_threshold"])
def test_bucket_probe_settings_require_positive_values(registry, setting):
    raw = json.loads(registry.read_text(encoding="utf-8"))
    raw["control"].setdefault("bucket_pool", {})["frontend_probes"] = {"web-test": {setting: 0}}
    registry.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match=setting):
        load_frontends(registry)
