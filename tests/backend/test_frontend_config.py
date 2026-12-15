from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_backend.config import FrontendConfig, StorageConfig, load_frontends
from channel_gateway.web_im_tool import WebIMParser

EXAMPLE = Path(__file__).resolve().parents[2] / "deploy/environments/reference/common/frontends.json"


def test_minimal_frontend_uses_deployment_defaults_without_bucket_credentials():
    config = FrontendConfig.model_validate(
        {
            "frontend_id": "web-test",
            "provider": "web",
            "send_msg_url": "http://frontend/outbound",
            "bucket": {},
        }
    )
    assert config.control.port == 8001
    assert config.control.bucket_pool.namespace == "opencode-sv"
    assert config.control.bucket_pool.data_pvc == "opencode-data-pvc"
    assert config.bucket.adapter.port == 4096
    assert config.bucket.workspace_root == Path("/mnt/env/workspaces")
    assert config.bucket.permissions_file == Path(
        "/mnt/common/{frontend_id}/config/user-permissions.yaml"
    )
    assert config.model_dump()["frontend_id"] == "web-test"
    assert "id" not in config.model_dump()
    runtime = config.bucket_config(EXAMPLE, "opencode-bucket-web-test-0123456789ab")
    assert runtime.frontend_id == "web-test"
    assert not hasattr(runtime, "credential_file")
    assert not hasattr(runtime, "rpc_port")


def test_default_values_can_still_be_overridden():
    raw = load_frontends(EXAMPLE).frontend("web-test").model_dump(mode="json")
    raw["control"].update(port=8100)
    raw["control"]["bucket_pool"].update(max_sessions_per_bucket=8, namespace="test")
    raw["bucket"].update(limits={"file_bytes": 3000}, adapter={"port": 4106})
    config = FrontendConfig.model_validate(raw)
    assert config.control.port == 8100
    assert config.control.bucket_pool.max_sessions_per_bucket == 8
    runtime = config.bucket_config(EXAMPLE, "opencode-bucket-web-test-0123456789ab")
    assert runtime.adapter.port == 4106
    assert runtime.limits.file_bytes == 3000


def selected_config():
    config = load_frontends(EXAMPLE).frontend("web-test")
    return config


def test_shared_frontend_preserves_callback_and_storage(tmp_path, monkeypatch):
    config = selected_config()
    cu = config.control_config()
    runtime = config.bucket_config(EXAMPLE, "opencode-bucket-web-test-0123456789ab")
    assert list(cu.frontends) == ["web-test"]
    frontend = cu.frontends["web-test"]
    assert frontend.channel_config["send_msg_url"] == config.send_msg_url
    assert runtime.bucket_id == "opencode-bucket-web-test-0123456789ab"
    assert not hasattr(runtime, "storage")
    assert frontend.attachment_storage.key_prefix == "web-outbound"
    assert frontend.attachment_storage.presign_expiry_seconds == 3600
    assert config.instance_idle_ttl_seconds == 3600
    assert runtime.frontend_config_file == EXAMPLE.resolve()

    captured = {}

    def client(service, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("boto3.client", client)
    WebIMParser.storage_client(frontend.attachment_storage)
    assert captured["aws_access_key_id"] == config.attachment_storage.access_key.get_secret_value()
    assert (
        captured["aws_secret_access_key"] == config.attachment_storage.secret_key.get_secret_value()
    )
    assert captured["aws_secret_access_key"] not in repr(runtime)


@pytest.mark.parametrize(
    "invalid",
    ["unregistered", "opencode-bucket-other-0123456789ab", "opencode-bucket-web-test-0123456789ag"],
)
def test_kubernetes_bucket_selection(invalid):
    config = selected_config()
    with pytest.raises(ValueError, match="scheduler-issued"):
        config.bucket_config(EXAMPLE, invalid)


def test_no_duplicate_runtime_storage_and_profile_validation():
    raw = load_frontends(EXAMPLE).frontend("web-test").model_dump(mode="json")
    raw["bucket"]["storage"] = raw["attachment_storage"]
    with pytest.raises(ValidationError):
        FrontendConfig.model_validate(raw)
    raw["bucket"].pop("storage")
    raw["profile_id"] = "unknown"
    with pytest.raises(ValidationError, match="Extra inputs"):
        FrontendConfig.model_validate(raw)


def test_storage_file_credentials_still_supported(tmp_path):
    key = tmp_path / "key"
    key.write_text("file-credential\n")
    storage = StorageConfig(
        endpoint="http://minio:9000", bucket="attachments", access_key_file=key, secret_key_file=key
    )
    assert storage.credential("access_key") == "file-credential"
    with pytest.raises(ValidationError, match="exactly one"):
        StorageConfig(
            endpoint="http://minio:9000",
            bucket="attachments",
            access_key="inline",
            access_key_file=key,
            secret_key_file=key,
        )


def test_kubernetes_mounts_same_frontend_and_uses_pod_identity():
    import yaml

    manifests = list(
        yaml.safe_load_all((Path(__file__).resolve().parents[2] / "deploy/environments/reference/k8s/backend.yaml").read_text())
    )
    workloads = [m for m in manifests if m["kind"] in {"Deployment", "StatefulSet"}]
    for workload in workloads:
        pod = workload["spec"]["template"]["spec"]
        container = pod["containers"][0]
        assert "/mnt/common/frontends.json" in container["args"]
        assert not any(v["name"] == "frontend" for v in pod["volumes"])
        assert (
            next(v for v in pod["volumes"] if v["name"] == "common")["persistentVolumeClaim"][
                "claimName"
            ]
            == "opencode-common-pvc"
        )
        if workload["kind"] == "StatefulSet":
            assert container["args"][-2:] == ["--bucket-id", "$(POD_NAME)"]
