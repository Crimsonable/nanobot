"""Bucket code mounts must not expose unrelated services or hide runtime dependencies."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_backend.config import AdapterConfig, BucketConfig, FrontendConfig
from container_up.bucket_manager import BucketManager
from scripts.migrate_agent_adapter import convert_configuration

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("directory", ["", ".", "/mnt/source", "../private", "plugins/../private",
    "plugins\\private", "plugins/", "agent_adapter", "agent_adapter/private"])
def test_source_mounts_reject_root_escape_and_overlap(directory):
    with pytest.raises(ValueError):
        AdapterConfig(source_dirs=["agent_adapter", directory])


def test_source_mounts_cannot_omit_adapter():
    with pytest.raises(ValueError, match="must include agent_adapter"):
        AdapterConfig(source_dirs=["opencode_plugin"])


def test_custom_plugin_directory_is_preserved_in_upgrade_and_deployment():
    upgraded = convert_configuration({"frontends": [{"frontend_id": "web", "provider": "web",
        "bucket": {"opencode": {"plugin_dir": "/mnt/source/plugins/custom"}}}]})
    frontend = FrontendConfig.model_validate(upgraded["frontends"][0])
    pod = BucketManager(frontend.control_config()).deployment(
        "opencode-bucket-web-0123456789ab", "web", "test")["spec"]["template"]["spec"]
    mounts = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "source"]
    assert {(m["mountPath"], m["subPath"]) for m in mounts} == {
        ("/mnt/source/agent_adapter", "agent_adapter"),
        ("/mnt/source/plugins/custom", "plugins/custom"),
    }
    assert all(m["readOnly"] for m in mounts)


def test_adapter_entry_loads_with_only_adapter_source_and_installed_shared_package(tmp_path):
    source, installed = tmp_path / "source", tmp_path / "site-packages"
    for package, destination in [("agent_adapter", source), ("agent_backend", installed)]:
        shutil.copytree(ROOT / package, destination / package,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    config = BucketConfig(bucket_id="b", frontend_id="web", state_root=tmp_path / "state",
        common_root=tmp_path / "common", workspace_root=tmp_path / "users",
        adapter={"context_root": tmp_path / "context"})
    # Isolated Python cannot import code from the repository working directory
    # or PYTHONPATH. Only the two runtime packages above are made available.
    script = """
import asyncio, json, os, sys
from pathlib import Path
source, installed, config = sys.argv[1:]
sys.path[:0] = [source, installed]
import agent_backend, agent_adapter.__main__ as entry
assert Path(agent_backend.__file__).parent == Path(installed) / 'agent_backend'
assert Path(entry.__file__).parent == Path(source) / 'agent_adapter'
os.environ['MANAGED_BUCKET'] = config
os.environ['ADAPTER_TOKEN'] = 'packaging-test'
def serve(app, **options):
    assert options['host'] == '0.0.0.0'
    assert '/v1/health' in {route.path for route in app.routes}
    asyncio.run(app.state.service.close())
entry.uvicorn.run = serve
entry.main()
assert not any(name.split('.')[0] in {'container_up', 'channel_gateway', 'asset_sync'} for name in sys.modules)
"""
    subprocess.run([sys.executable, "-I", "-c", script, str(source), str(installed),
        json.dumps(config.model_dump(mode="json"))], cwd=tmp_path, check=True,
        capture_output=True, text=True, timeout=30)
