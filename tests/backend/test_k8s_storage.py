import json
from pathlib import Path

import yaml

from agent_backend.config import GatewaySettings, load_frontends
from container_up.bucket_manager import BucketManager

ROOT = Path(__file__).resolve().parents[2]


def test_publication_cleanup_uses_only_runtime_and_read_only_plugin_from_its_namespace():
    for name in ("reference", "formal"):
        manifests = ROOT / "deploy" / "environments" / name / "k8s"
        backend = next(item for item in yaml.safe_load_all((manifests / "backend.yaml").read_text(
            encoding="utf-8")) if item["kind"] == "Deployment" and item["metadata"]["name"] == "container-up")
        job = yaml.safe_load((manifests / "publication-cleanup.yaml").read_text(encoding="utf-8"))
        assert job["kind"] == "CronJob" and job["metadata"]["namespace"] == backend["metadata"]["namespace"]
        spec = job["spec"]
        assert spec["schedule"] == "*/5 * * * *" and spec["concurrencyPolicy"] == "Forbid"
        pod = spec["jobTemplate"]["spec"]["template"]["spec"]
        server = backend["spec"]["template"]["spec"]
        assert pod["nodeSelector"] == server["nodeSelector"]
        assert not pod["automountServiceAccountToken"]
        claims = {v["persistentVolumeClaim"]["claimName"] for v in server["volumes"]
                  if v["name"] in {"source", "data"}}
        assert {v["persistentVolumeClaim"]["claimName"] for v in pod["volumes"]} == claims
        container, = pod["containers"]
        assert container["command"][-2:] == ["--sweep", "/runtime"]
        assert {(v["subPath"], v.get("readOnly", False)) for v in container["volumeMounts"]} == {
            ("runtime", False), ("opencode_plugin", True)}


def test_shared_instructions_use_the_bucket_container_mount():
    config = load_frontends(ROOT / "deploy/environments/reference/common/frontends.json").frontend("web-test")
    native = json.loads(
        (ROOT / "deploy/environments/reference/common/web-test/config/opencode-server.json").read_text(encoding="utf-8")
    )
    assert native["instructions"] == ["/mnt/common/web-test/app/templates/AGENTS.md"]
    deployment = BucketManager(config.control_config()).deployment(
        "opencode-bucket-web-test-0123456789ab", config.frontend_id, password="test"
    )
    mounts = deployment["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    assert any(
        m["mountPath"] == "/mnt/common/web-test/app"
        and m["subPath"] == "web-test/app"
        and m["readOnly"]
        for m in mounts
    )


def test_services_mount_source_but_buckets_only_mount_adapter_and_plugin():
    config = load_frontends(ROOT / "deploy/environments/reference/common/frontends.json").frontend("web-test")
    workloads = []
    for path in [
        "deploy/environments/reference/k8s/backend.yaml",
        "deploy/environments/reference/k8s/engineering-scene-mcp.yaml",
        "deploy/environments/reference/k8s/hazard-expert-mcp.yaml",
    ]:
        workloads.extend(
            d
            for d in yaml.safe_load_all((ROOT / path).read_text(encoding="utf-8"))
            if d["kind"] == "Deployment"
        )
    runtime = BucketManager(config.control_config()).deployment(
        "opencode-bucket-web-test-0123456789ab", config.frontend_id, password="test"
    )
    workloads.append(runtime)
    for deployment in workloads:
        pod = deployment["spec"]["template"]["spec"]
        container = pod["containers"][0]
        mounts = container["volumeMounts"]
        source = next(
            v
            for v in pod["volumes"]
            if v.get("persistentVolumeClaim", {}).get("claimName") == "opencode-source-pvc"
        )
        source_mounts = [m for m in mounts if m["name"] == source["name"]]
        if deployment is runtime:
            assert source_mounts == [
                {"name": source["name"], "mountPath": "/mnt/source/agent_adapter", "subPath": "agent_adapter", "readOnly": True},
                {"name": source["name"], "mountPath": "/mnt/source/opencode_plugin", "subPath": "opencode_plugin", "readOnly": True},
            ]
        else:
            assert len(source_mounts) == 1
            assert source_mounts[0]["mountPath"] == "/mnt/source" and source_mounts[0]["readOnly"]
        assert container["workingDir"] == (
            "/opt/runtime-context" if container["name"] == "opencode" else container["workingDir"]
        )
        assert pod["nodeSelector"] == {"opencode-runtime": "true"}
        assert not any(
            m["mountPath"] in {"/opt/app", "/opt/public", "/opt/opencode-plugin"} for m in mounts
        )
    mounts = runtime["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    assert any(m["mountPath"] == "/opt/agent" and m["readOnly"] for m in mounts)
    assert config.bucket.adapter.backend == "opencode"
    for name in ["Dockerfile.container_up", "Dockerfile.opencode"]:
        docker = (ROOT / name).read_text(encoding="utf-8")
        assert not any(
            line.startswith(
                (
                    "COPY agent_backend ",
                    "COPY container_up ",
                    "COPY public ",
                )
            )
            for line in docker.splitlines()
        )
    docker = (ROOT / "Dockerfile.opencode").read_text(encoding="utf-8")
    assert "COPY vendor/plugin" not in docker and "COPY vendor/opencode" not in docker
    other = BucketManager(config.control_config()).deployment(
        "opencode-bucket-web-test-abcdef123456", config.frontend_id, password="test"
    )
    for workload in [runtime, other]:
        volumes = {v["name"]: v for v in workload["spec"]["template"]["spec"]["volumes"]}
        assert volumes["engine"]["hostPath"] == {
            "path": "/data/opencode_backend_k8s/opencode",
            "type": "Directory",
        }
    config.control.bucket_pool.engine_host_path = "/custom/opencode"
    custom = BucketManager(config.control_config()).deployment(
        "opencode-bucket-web-test-0123456789ab", config.frontend_id, password="test"
    )
    volume = next(
        v for v in custom["spec"]["template"]["spec"]["volumes"] if v["name"] == "engine"
    )
    assert volume["hostPath"]["path"] == "/custom/opencode"
    native = yaml.safe_load(
        (ROOT / "deploy/environments/reference/common/web-test/config/opencode-server.json").read_text(encoding="utf-8")
    )
    assert native["update"] == "disable"
    assert native["skills"] == ["/mnt/common/web-test/app/skills", ".agents/skills"]
    assert "COPY --chown=mcp:mcp hazard_expert_mcp" not in (
        ROOT / "hazard_expert_mcp/Dockerfile"
    ).read_text(encoding="utf-8")


def test_original_pvc_mounts_match_control_and_dynamic_buckets():
    config = load_frontends(ROOT / "deploy/environments/reference/common/frontends.json").frontend("web-test")
    docs = list(
        yaml.safe_load_all((ROOT / "deploy/environments/reference/k8s/backend.yaml").read_text(encoding="utf-8"))
    )
    control = next(d for d in docs if d["kind"] == "Deployment")
    runtime = BucketManager(config.control_config()).deployment(
        "opencode-bucket-web-test-0123456789ab", config.frontend_id, password="test"
    )
    for deployment in [control, runtime]:
        pod = deployment["spec"]["template"]["spec"]
        volumes = {v["name"]: v for v in pod["volumes"]}
        mounts = {m["mountPath"]: m for m in pod["containers"][0]["volumeMounts"]}
        for path, claim, readonly in [
            (
                "/mnt/env" if deployment is control else "/mnt/env/workspaces/web-test",
                "opencode-data-pvc",
                False,
            ),
            *[(path, "opencode-source-pvc", True) for path in (
                ["/mnt/source"] if deployment is control else
                ["/mnt/source/agent_adapter", "/mnt/source/opencode_plugin"])],
            (
                "/mnt/common" if deployment is control else "/mnt/common/web-test/app",
                "opencode-common-pvc",
                True,
            ),
        ]:
            mount = mounts[path]
            assert mount.get("readOnly", False) == readonly
            assert volumes[mount["name"]]["persistentVolumeClaim"]["claimName"] == claim
        assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "opencode-state-pvc"
    mounts = {
        m["mountPath"]: m
        for m in runtime["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    }
    assert "/mnt/common" not in mounts
    assert "/mnt/env" not in mounts
    assert "/mnt/env/workspaces" not in mounts
    assert mounts["/mnt/env/workspaces/web-test"]["subPath"] == "workspaces/web-test"
    assert "/mnt/common/web-test" not in mounts
    assert mounts["/mnt/common/web-test/app"]["subPath"] == "web-test/app"
    assert mounts["/mnt/common/web-test/config"]["subPath"] == "web-test/config"
    assert mounts["/mnt/common/web-test/config"]["readOnly"] is True
    assert mounts["/mnt/common/frontends.json"]["subPath"] == "frontends.json"
    config.frontend_id = "qxt-main"
    other = BucketManager(config.control_config()).deployment(
        "opencode-bucket-qxt-main-abcdef123456", config.frontend_id, password="test"
    )
    mounts = other["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    assert {m["subPath"] for m in mounts if m["name"] == "common"} == {
        "qxt-main/app",
        "qxt-main/config",
        "frontends.json",
    }
    assert [m for m in mounts if m["name"] == "workspace"] == [
        {
            "name": "workspace",
            "mountPath": "/mnt/env/workspaces/qxt-main",
            "subPath": "workspaces/qxt-main",
        }
    ]
    assert config.bucket.workspace_root == Path("/mnt/env/workspaces")
    assert not any(d["kind"] == "StatefulSet" for d in docs)
    assert {d["metadata"]["name"] for d in docs if d["kind"] == "Deployment"} == {"container-up"}


def test_frontend_configuration_uses_common_pvc_without_global_credentials():
    config = load_frontends(ROOT / "deploy/environments/reference/common/frontends.json").frontend("web-test")
    docs = list(
        yaml.safe_load_all((ROOT / "deploy/environments/reference/k8s/backend.yaml").read_text(encoding="utf-8"))
    )
    control = next(d for d in docs if d["kind"] == "Deployment")
    runtime = BucketManager(config.control_config()).deployment(
        "opencode-bucket-web-test-0123456789ab", config.frontend_id, password="test"
    )
    for deployment in [control, runtime]:
        pod = deployment["spec"]["template"]["spec"]
        assert not any(v["name"] in {"config", "secrets"} for v in pod["volumes"])
        assert not any(
            m["mountPath"] in {"/etc/agent", "/run/secrets"}
            for m in pod["containers"][0]["volumeMounts"]
        )
        assert pod["automountServiceAccountToken"] is False
    cfg = config.bucket_config(
        ROOT / "deploy/environments/reference/common/frontends.json", "opencode-bucket-web-test-0123456789ab"
    )
    assert cfg.adapter.resources_file == Path("/mnt/common/web-test/config/agent-resources.json")
    assert cfg.permissions_file == Path("/mnt/common/web-test/config/user-permissions.yaml")


def test_gateway_and_control_share_pod_with_distinct_service_ports():
    config = load_frontends(ROOT / "deploy/environments/reference/common/frontends.json")
    gateway = GatewaySettings()
    docs = list(
        yaml.safe_load_all((ROOT / "deploy/environments/reference/k8s/backend.yaml").read_text(encoding="utf-8"))
    )
    deployments = [d for d in docs if d["kind"] == "Deployment"]
    assert len(deployments) == 1
    deployment = deployments[0]
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"]["type"] == "Recreate"
    pod = deployment["spec"]["template"]["spec"]
    containers = {c["name"]: c for c in pod["containers"]}
    assert set(containers) == {"control", "gateway"}
    services = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "Service"}
    for name, service_name, port in [
        ("control", "container-up", config.control.port),
        ("gateway", "channel-gateway", gateway.port),
    ]:
        container = containers[name]
        service = services[service_name]
        assert service["selector"] == deployment["spec"]["template"]["metadata"]["labels"]
        target = service["ports"][0]["targetPort"]
        assert container["ports"] == [{"name": target, "containerPort": port}]
        assert service["ports"][0]["port"] == 8000
        for probe in ["readinessProbe", "livenessProbe"]:
            assert container[probe]["httpGet"]["port"] == target
        assert "/mnt/common/frontends.json" in container["args"]
    assert config.control.port != gateway.port
    assert gateway.control_url == f"http://127.0.0.1:{config.control.port}"
    assert config.control.state_root != gateway.state_root
    runtime = config.frontend("web-test").bucket_config(
        ROOT / "deploy/environments/reference/common/frontends.json", "opencode-bucket-web-test-0123456789ab"
    )
    assert runtime.gateway_url == "http://channel-gateway:8000"
    assert services["container-up"]["type"] == "ClusterIP"
    assert services["channel-gateway"]["ports"][0]["nodePort"] == 30081
    assert pod["serviceAccountName"] == "container-up"
    assert pod["automountServiceAccountToken"] is False
    mounts = {m["mountPath"]: m for m in containers["control"]["volumeMounts"]}
    token = mounts["/var/run/secrets/kubernetes.io/serviceaccount"]
    volume = next(v for v in pod["volumes"] if v["name"] == token["name"])
    assert volume["projected"]["sources"][0]["serviceAccountToken"]["path"] == "token"
    assert not any(m["name"] == token["name"] for m in containers["gateway"]["volumeMounts"])


def test_local_nfs_selector_and_unified_server_paths():
    source = (ROOT / "deploy/environments/reference/k8s/storage.yaml").read_text(encoding="utf-8")
    for backend in ["local", "nfs"]:
        manifest = yaml.safe_load(
            source.replace("&storage_backend local", "&storage_backend " + backend)
        )
        volumes = {
            v["metadata"]["name"]: v for v in manifest["items"] if v["kind"] == "PersistentVolume"
        }
        claims = {
            v["metadata"]["name"]: v
            for v in manifest["items"]
            if v["kind"] == "PersistentVolumeClaim"
        }
        for name in ["data", "source", "common"]:
            labels = claims[f"opencode-{name}-pvc"]["spec"]["selector"]["matchLabels"]
            assert labels["opencode.io/storage-backend"] == backend
            pv = volumes[f"opencode-{name}-pv-{backend}"]
            assert pv["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
            storage = pv["spec"]["hostPath" if backend == "local" else "nfs"]
            assert storage["path"] == f"/data/opencode_backend_k8s/{name}"
        assert "hostPath" in volumes["opencode-state-pv-local"]["spec"]


def test_bucket_upgrade_preserves_sleeping_and_running_replica_counts():
    from scripts.render_bucket_updates import render

    config = load_frontends(ROOT / "deploy/environments/reference/common/frontends.json").frontend("web-test")
    manager = BucketManager(config.control_config())
    current = [
        manager.deployment("opencode-bucket-web-test-0123456789ab", config.frontend_id, password="test"),
        manager.deployment("opencode-bucket-web-test-abcdef012345", config.frontend_id, password="test"),
    ]
    current[0]["spec"]["replicas"] = 0
    for workload in current:
        workload["spec"]["template"]["spec"]["containers"][0]["workingDir"] = "/opt/app"
    output = render(config, {"items": current})
    assert [w["spec"]["replicas"] for w in output["items"]] == [0, 1]
    assert all(
        w["spec"]["template"]["spec"]["containers"][0]["workingDir"] == "/mnt/source"
        for w in output["items"]
    )
    current[0]["metadata"]["labels"]["bucket-id"] = "another-bucket"
    import pytest

    with pytest.raises(ValueError, match="not owned"):
        render(config, {"items": current})
