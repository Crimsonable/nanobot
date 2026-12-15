import fnmatch
import hashlib
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from requests.exceptions import HTTPError

from agent_backend.config import FrontendsConfig
from asset_sync.__main__ import main
from asset_sync.hashing import file_sha256
from asset_sync.mcp import update_servers
from asset_sync.skills import file_manifest
from asset_sync.sync import frontend_lock


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def sdk(monkeypatch):
    state = SimpleNamespace(
        files={"SKILL.md": b"# demo\r\n", "scripts/run.sh": b"echo hi\n"},
        downloads=[], manifests=[], details=[], versions=[], calls=[], corrupt=False,
        endpoint="http://mcp.invalid/mcp/", fail=False, auth_fields={"auth": {"type": "none"}},
        errors={}, closed=0, app_list=[{"id": 49, "name": "ocr"}],
        pages={None: {"items": [
            {"version_id": "uuid-old", "version_name": "v1", "publish_status": "published",
             "created_at": "2026-01-01T00:00:00Z"},
            {"version_id": "uuid-draft", "version_name": "v3", "publish_status": "draft",
             "created_at": "2026-03-01T00:00:00Z"},
        ], "next_page_token": "next"},
            "next": {"items": [
                {"version_id": "uuid-new", "version_name": "v2", "publish_status": "published",
                 "created_at": "2026-02-01T00:00:00Z"},
            ], "next_page_token": None}},
        before_mcp=None, skill_list=[{"path": "skills/demo", "repository_id": 42}],
    )

    def fail(stage):
        if stage in state.errors:
            raise state.errors[stage]

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def raise_for_status(self):
            if state.fail:
                raise HTTPError("catalog unavailable")

        def json(self):
            if hasattr(state, "catalog_body"):
                return state.catalog_body
            return {"data": {"mcp_config": {
                "endpoint": state.endpoint, "transport": "streamable_http",
                **state.auth_fields, "capabilities": {"tools": [{"name": "ocr"}]},
            }}}

    class Session:
        def get(self, url, **kwargs):
            state.calls.append((url, kwargs))
            fail("catalog")
            if state.before_mcp:
                state.before_mcp()
            return Response()

        def close(self):
            state.closed += 1

    class AssetClient:
        def __init__(self, **kwargs):
            state.calls.append(("asset-client", kwargs))
            self.session = Session()

        def list_apps(self, **kwargs):
            assert kwargs["kind"] == "mcp"
            fail("apps")
            return {"items": state.app_list}

        def list_asset_versions(self, asset_id, **kwargs):
            state.versions.append((asset_id, kwargs))
            fail("versions")
            return state.pages[kwargs["page_token"]]

        def list_version_files(self, asset_id, version):
            state.manifests.append((asset_id, version))
            fail("manifest")
            if hasattr(state, "manifest"):
                return state.manifest
            return {"items": [{"path": name, "sha256": hashlib.sha256(content).hexdigest().upper()}
                              for name, content in state.files.items()]}

    class PublicClient:
        def __init__(self, **kwargs):
            state.calls.append(("public-client", kwargs))
            self.session = Session()

        def list_skills(self, **kwargs):
            state.details.append(kwargs)
            fail("skills")
            return state.skill_list

    def snapshot_download(**kwargs):
        state.downloads.append(kwargs)
        fail("download")
        if state.fail:
            raise HTTPError("download unavailable")
        target = Path(kwargs["local_dir"])
        for name in state.files:
            if not any(fnmatch.fnmatchcase(name, pattern) for pattern in kwargs["allow_patterns"]):
                continue
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"bad" if state.corrupt else state.files[name])
        return str(target)

    module = ModuleType("zhicheng")
    module.ZhichengAssetClient = AssetClient
    module.ZhichengPublicClient = PublicClient
    constants = ModuleType("zhicheng.constants")
    constants.DEFAULT_ZHICHENG_DOMAIN = "http://sdk.invalid"
    snapshots = ModuleType("zhicheng.snapshot_download")
    snapshots.snapshot_download = snapshot_download
    monkeypatch.setitem(sys.modules, "zhicheng", module)
    monkeypatch.setitem(sys.modules, "zhicheng.constants", constants)
    monkeypatch.setitem(sys.modules, "zhicheng.snapshot_download", snapshots)
    for name, errors in {
        "zhicheng.asset_client": ["ZhichengAssetApiError"],
        "zhicheng.open_client": ["ZhichengOpenApiError"],
        "zhicheng.errors": ["FileDownloadError", "FileIntegrityError"],
    }.items():
        module = ModuleType(name)
        for error in errors:
            setattr(module, error, type(error, (RuntimeError,), {}))
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("ZHICHENG_TOKEN", "fixture-token")
    monkeypatch.setenv("ZHICHENG_DOMAIN", "http://sdk.invalid")
    return state


@pytest.fixture
def setup(tmp_path):
    common = tmp_path / "common"
    config = common / "web-a/config/custom.json"
    write_json(config, {"skills": ["keep-skills"], "mcp_servers": {
        "keep": {"transport": "http", "url": "http://keep.invalid"}}})
    registry = common / "frontends.json"
    write_json(registry, {"frontends": [
        {"frontend_id": "web-a", "provider": "web", "asset_sync": True,
         "bucket": {"common_root": str(common), "adapter": {"resources_file": str(config)}}},
        {"frontend_id": "web-b", "provider": "web", "asset_sync": False, "bucket": {}},
    ]})
    return SimpleNamespace(
        args=["--frontends", str(registry)],
        common=common, config=config, registry=registry,
        skill=common / "web-a/app/skills/demo",
    )



@pytest.mark.parametrize("auth_fields", [
    {"auth": {"type": "none"}},
    {"auth": {"type": "bearer", "header": "Authorization"}},
    {"auth": {"type": "unsupported"}},
    {"auth": None},
    {},
], ids=["none", "bearer", "unknown", "null", "missing"])
def test_entrypoint_latest_version_hash_before_download_and_mcp_mtime(setup, sdk, auth_fields):
    sdk.auth_fields = auth_fields
    existing = json.loads(setup.config.read_text())
    existing["mcp_servers"]["ocr"] = {
        "transport": "http", "url": sdk.endpoint, "oauth": {"clientId": "old-client"},
        "headers": {"Authorization": "Bearer old-fixture-token"},
    }
    write_json(setup.config, existing)
    assert main(setup.args) == 0
    assert sdk.details == [{"page_token": None}]
    assert sdk.manifests == [("42", "v2")]
    download = sdk.downloads[0]
    assert download["repo_type"] == "skill"
    assert download["revision"] == "v2"
    assert download["allow_patterns"] == ["SKILL.md", "scripts/run.sh"]
    assert (setup.skill / "SKILL.md").read_bytes() == sdk.files["SKILL.md"]
    assert not (setup.common / "web-b").exists()
    assert not (setup.config.parent / "agent-resources.json").exists()
    data = json.loads(setup.config.read_text())
    assert data["skills"] == ["keep-skills"]
    assert set(data["mcp_servers"]) == {"keep", "ocr"}
    assert data["mcp_servers"]["ocr"] == {
        "transport": "http", "url": sdk.endpoint}
    url, request = next(call for call in sdk.calls if "/catalog/" in call[0])
    assert url == "http://sdk.invalid/asset/api/v1/catalog/apps/49"
    assert request["headers"]["Authorization"] == "Bearer fixture-token"

    times = setup.config.stat().st_mtime_ns, (setup.skill / "SKILL.md").stat().st_mtime_ns
    assert main(setup.args) == 0
    assert len(sdk.downloads) == 1
    assert times == (setup.config.stat().st_mtime_ns, (setup.skill / "SKILL.md").stat().st_mtime_ns)


def test_only_changed_files_download_and_deleted_remote_files_removed(setup, sdk):
    assert main(setup.args) == 0
    sdk.files["SKILL.md"] = b"# changed\n"
    sdk.files["references/x.bin"] = b"\x00\xff"
    assert main(setup.args) == 0
    assert sdk.downloads[-1]["allow_patterns"] == ["SKILL.md", "references/x.bin"]
    del sdk.files["scripts/run.sh"]
    assert main(setup.args) == 0
    assert len(sdk.downloads) == 2
    assert not (setup.skill / "scripts/run.sh").exists()


def test_entrypoint_syncs_all_manifest_files_without_name_filters(setup, sdk):
    bytecode = "scripts/__pycache__/tool.cpython-313.pyc"
    sdk.files.update({
        ".DS_Store": b"\x00\xffdesktop",
        ".git/HEAD": b"ref: refs/heads/main\n",
        bytecode: b"\xf3\r\n\x00bytecode",
        "scripts/cached.pyo": b"\x00\xffoptimized",
        "standalone.pyc": b"\x00\xffstandalone",
    })
    assert main(setup.args) == 0
    assert set(sdk.downloads[0]["allow_patterns"]) == set(sdk.files)
    assert {path.relative_to(setup.skill).as_posix(): path.read_bytes()
            for path in setup.skill.rglob("*") if path.is_file()} == sdk.files

    mtimes = {name: (setup.skill / name).stat().st_mtime_ns for name in sdk.files}
    assert main(setup.args) == 0
    assert len(sdk.downloads) == 1
    assert mtimes == {name: (setup.skill / name).stat().st_mtime_ns for name in sdk.files}

    sdk.files[bytecode] = b"\x00\xffupdated bytecode"
    del sdk.files[".DS_Store"]
    (setup.skill / "scripts/__pycache__/local.pyc").write_bytes(b"local cache")
    assert main(setup.args) == 0
    assert len(sdk.downloads) == 2
    assert sdk.downloads[-1]["allow_patterns"] == [bytecode]
    assert {path.relative_to(setup.skill).as_posix(): path.read_bytes()
            for path in setup.skill.rglob("*") if path.is_file()} == sdk.files


def test_download_mismatch_and_failure_preserve_installed_skill(setup, sdk):
    assert main(setup.args) == 0
    previous = (setup.skill / "SKILL.md").read_bytes()
    sdk.files["SKILL.md"] = b"# new\n"
    sdk.corrupt = True
    assert main(setup.args) == 0
    assert (setup.skill / "SKILL.md").read_bytes() == previous
    sdk.fail = True
    assert main(setup.args) == 0
    assert (setup.skill / "SKILL.md").read_bytes() == previous
    sdk.corrupt = sdk.fail = False
    assert main(setup.args) == 0
    assert (setup.skill / "SKILL.md").read_bytes() == b"# new\n"


@pytest.mark.parametrize("stage", ["skills", "apps", "versions", "manifest", "download", "catalog"])
@pytest.mark.parametrize("error_kind", ["http", "timeout", "sdk", "json"])
def test_platform_errors_warn_preserve_assets_and_recover(setup, sdk, capsys, stage, error_kind):
    from requests.exceptions import JSONDecodeError, Timeout
    from zhicheng.asset_client import ZhichengAssetApiError
    from zhicheng.open_client import ZhichengOpenApiError

    assert main(setup.args) == 0
    previous_skill = (setup.skill / "SKILL.md").read_bytes()
    previous_config = setup.config.read_bytes()
    sdk.files["SKILL.md"] = b"# next release\n"
    sdk.endpoint = "http://mcp.invalid/new"
    sdk_error = ZhichengOpenApiError if stage == "skills" else ZhichengAssetApiError
    sdk.errors[stage] = {
        "http": HTTPError("503 platform unavailable"),
        "timeout": Timeout("platform timed out"),
        "sdk": sdk_error("platform service error"),
        "json": JSONDecodeError("invalid response", "not json", 0),
    }[error_kind]

    assert main(setup.args) == 0
    output = capsys.readouterr()
    assert "warning:" in output.out + output.err
    assert sdk.closed == 4
    if stage in {"skills", "apps", "catalog"}:
        assert setup.config.read_bytes() == previous_config
    else:
        assert json.loads(setup.config.read_text())["mcp_servers"]["ocr"]["url"] == sdk.endpoint
    if stage == "catalog":
        assert (setup.skill / "SKILL.md").read_bytes() == sdk.files["SKILL.md"]
    else:
        assert (setup.skill / "SKILL.md").read_bytes() == previous_skill

    sdk.errors.clear()
    assert main(setup.args) == 0
    assert (setup.skill / "SKILL.md").read_bytes() == sdk.files["SKILL.md"]
    assert json.loads(setup.config.read_text())["mcp_servers"]["ocr"]["url"] == sdk.endpoint


def test_platform_error_does_not_stop_other_assets_or_frontends(setup, sdk, monkeypatch):
    from zhicheng import ZhichengAssetClient

    assert main(setup.args) == 0
    original = (setup.skill / "SKILL.md").read_bytes()
    sdk.skill_list.append({"path": "skills/other", "repository_id": 43})
    sdk.files["SKILL.md"] = b"# next release\n"
    data = json.loads(setup.registry.read_text())
    data["frontends"][1]["asset_sync"] = True
    data["frontends"][1]["bucket"]["common_root"] = str(setup.common)
    write_json(setup.registry, data)
    second_config = setup.common / "web-b/config/agent-resources.json"
    write_json(second_config, {})
    list_versions = ZhichengAssetClient.list_asset_versions

    def versions(client, asset_id, **kwargs):
        if asset_id == "42":
            raise HTTPError("503 platform unavailable")
        return list_versions(client, asset_id, **kwargs)

    monkeypatch.setattr(ZhichengAssetClient, "list_asset_versions", versions)
    assert main(setup.args) == 0
    assert (setup.skill / "SKILL.md").read_bytes() == original
    for frontend in ("web-a", "web-b"):
        assert (setup.common / frontend / "app/skills/other/SKILL.md").read_bytes() == sdk.files["SKILL.md"]
    assert "ocr" in json.loads(second_config.read_text())["mcp_servers"]


def test_failed_platform_mcp_preserves_config_and_updates_other_mcp(setup, sdk, monkeypatch):
    from zhicheng import ZhichengAssetClient

    assert main(setup.args) == 0
    sdk.app_list.append({"id": 50, "name": "other"})
    previous = json.loads(setup.config.read_text())["mcp_servers"]["ocr"]
    sdk.endpoint = "http://mcp.invalid/new"
    session = type(ZhichengAssetClient().session)
    get = session.get

    def fetch(client, url, **kwargs):
        if url.endswith("/49"):
            raise HTTPError("503 platform unavailable")
        return get(client, url, **kwargs)

    monkeypatch.setattr(session, "get", fetch)
    assert main(setup.args) == 0
    servers = json.loads(setup.config.read_text())["mcp_servers"]
    assert servers["ocr"] == previous
    assert servers["other"]["url"] == sdk.endpoint


@pytest.mark.parametrize("reason,exit_code", [(HTTPError("503"), 0), (PermissionError("disk denied"), 1)])
def test_sdk_retry_exhaustion_distinguishes_network_and_local_errors(setup, sdk, reason, exit_code):
    from urllib3.exceptions import MaxRetryError

    sdk.errors["download"] = MaxRetryError(None, "/download", reason=reason)
    assert main(setup.args) == exit_code
    assert not setup.skill.exists()
    assert "ocr" in json.loads(setup.config.read_text())["mcp_servers"]


@pytest.mark.parametrize("error_name", ["FileDownloadError", "FileIntegrityError"])
def test_sdk_download_errors_skip_asset(setup, sdk, error_name):
    error = getattr(sys.modules["zhicheng.errors"], error_name)
    sdk.errors["download"] = error("incomplete download")
    assert main(setup.args) == 0
    assert not setup.skill.exists()


@pytest.mark.parametrize("stage", ["skills", "download", "catalog"])
@pytest.mark.parametrize("error", [PermissionError("disk denied"), OSError("disk full"),
                                    RuntimeError("internal error"), TypeError("programming error")])
def test_local_and_unexpected_errors_still_fail(setup, sdk, stage, error):
    sdk.errors[stage] = error
    assert main(setup.args) == 1


def test_local_config_failure_still_fails_alongside_platform_error(setup, sdk, capsys):
    setup.config.write_text("invalid json", encoding="utf-8")
    sdk.errors["download"] = HTTPError("503 platform unavailable")
    assert main(setup.args) == 1
    output = capsys.readouterr()
    assert "warning:" in output.out
    assert "mcp: error:" in output.out
    assert setup.config.read_text() == "invalid json"


def test_missing_sdk_still_fails_but_offline_check_works(setup, sdk, monkeypatch):
    monkeypatch.setitem(sys.modules, "zhicheng", None)
    assert main(setup.args) == 1
    assert main(setup.args + ["--check-config"]) == 0


@pytest.mark.parametrize("body", [None, [], {"code": "INTERNAL_ERROR"}, {"data": {"mcp_config": {
    "transport": "unsupported", "endpoint": "http://mcp.invalid"}}}])
def test_invalid_platform_mcp_preserves_previous_config(setup, sdk, body, capsys):
    assert main(setup.args) == 0
    previous = setup.config.read_bytes()
    sdk.catalog_body = body
    assert main(setup.args) == 0
    assert setup.config.read_bytes() == previous
    assert "warning:" in capsys.readouterr().out


@pytest.mark.parametrize("manifest", [None, {"items": []},
    {"items": [{"path": "../escape", "sha256": "0" * 64}]},
    {"items": [{"path": "SKILL.md", "sha256": "0" * 64}], "next_page_token": "more"},
])
def test_invalid_platform_manifest_preserves_previous_skill(setup, sdk, manifest, capsys):
    assert main(setup.args) == 0
    previous = (setup.skill / "SKILL.md").read_bytes()
    sdk.manifest = manifest
    assert main(setup.args) == 0
    assert (setup.skill / "SKILL.md").read_bytes() == previous
    assert len(sdk.downloads) == 1
    assert "warning:" in capsys.readouterr().out


def test_dry_run_only_reads_file_manifest_and_config(setup, sdk):
    before = setup.config.read_bytes(), setup.config.stat().st_mtime_ns
    assert main(setup.args + ["--dry-run"]) == 0
    assert sdk.manifests
    assert not sdk.downloads
    assert not setup.skill.exists()
    assert not (setup.common / "web-a/.asset-sync.lock").exists()
    assert before == (setup.config.read_bytes(), setup.config.stat().st_mtime_ns)


def test_check_and_disabled_frontends_make_no_sdk_calls(setup, sdk):
    assert main(setup.args + ["--check-config"]) == 0
    assert sdk.calls == []
    assert main(setup.args + ["--frontend", "web-b"]) == 2
    assert main(setup.args + ["--frontend", "unknown"]) == 2
    data = json.loads(setup.registry.read_text())
    data["frontends"][0]["asset_sync"] = False
    write_json(setup.registry, data)
    assert main(setup.args) == 0
    assert sdk.calls == []


def test_new_published_version_is_selected_next_run(setup, sdk):
    assert main(setup.args) == 0
    sdk.pages[None]["items"][1]["publish_status"] = "published"
    sdk.files["SKILL.md"] = b"# new release"
    assert main(setup.args) == 0
    assert sdk.manifests[-1] == ("42", "v3")
    assert sdk.downloads[-1]["revision"] == "v3"


def test_failed_frontend_does_not_stop_others(setup, sdk):
    data = json.loads(setup.registry.read_text())
    data["frontends"].insert(0, {"frontend_id": "aaa", "provider": "web",
                                "asset_sync": True, "bucket": {}})
    write_json(setup.registry, data)
    assert main(setup.args) == 1
    assert (setup.skill / "SKILL.md").exists()


def test_config_edit_during_download_is_preserved(setup, sdk):
    def edit():
        data = json.loads(setup.config.read_text())
        data["skills"] = ["edited-while-fetching"]
        write_json(setup.config, data)
    sdk.before_mcp = edit
    assert main(setup.args) == 0
    assert json.loads(setup.config.read_text())["skills"] == ["edited-while-fetching"]


def test_concurrent_sync_fails_without_removing_staging(setup, sdk):
    with frontend_lock(setup.common / "web-a"):
        assert main(setup.args) == 1
    assert not sdk.manifests
    assert main(setup.args) == 0


def test_interrupted_skill_is_restored_before_network_failure(setup, sdk):
    assert main(setup.args) == 0
    previous = setup.skill.with_name(".demo.previous")
    setup.skill.rename(previous)
    sdk.files["SKILL.md"] = b"changed"
    sdk.fail = True
    assert main(setup.args) == 0
    assert (setup.skill / "SKILL.md").read_bytes() == b"# demo\r\n"
    assert not previous.exists()


def test_hashes_original_bytes(tmp_path):
    path = tmp_path / "raw"
    payload = b"\xef\xbb\xbfA\r\n\x00\xff"
    path.write_bytes(payload)
    assert file_sha256(path) == hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("name", ["../escape", "/absolute", "a/../x", "a\\x", "C:/x", "./x", ""])
def test_unsafe_remote_paths_fail(name):
    with pytest.raises(ValueError):
        file_manifest([{"path": name, "sha256": "0" * 64}])


@pytest.mark.parametrize("payload", [
    {"items": [{"path": "SKILL.md"}]},
    {"items": [{"path": "SKILL.md", "sha256": "no"}]},
    {"items": [{"path": "SKILL.md", "sha256": "0" * 64}], "next_page_token": "more"},
    [{"path": "SKILL.md", "sha256": "0" * 64}, {"path": "SKILL.md", "sha256": "1" * 64}],
    [{"path": "folder/file", "sha256": "0" * 64}],
])
def test_invalid_manifests_fail(payload):
    with pytest.raises(ValueError):
        file_manifest(payload)


def test_switch_is_strict_bool():
    with pytest.raises(ValueError):
        FrontendsConfig.model_validate({"frontends": [{
            "frontend_id": "a", "provider": "web", "bucket": {}, "asset_sync": "true"}]})


def test_mcp_key_order_has_no_effect(tmp_path):
    path = tmp_path / "server.json"
    write_json(path, {"mcp_servers": {"x": {"transport": "http", "url": "http://x"}}})
    before = path.stat().st_mtime_ns
    assert update_servers(path, {"x": {"url": "http://x", "transport": "http"}}) == set()
    assert path.stat().st_mtime_ns == before


def test_all_enabled_frontends_receive_discovered_assets(setup, sdk):
    data = json.loads(setup.registry.read_text())
    data["frontends"][1]["asset_sync"] = True
    data["frontends"][1]["bucket"]["common_root"] = str(setup.common)
    write_json(setup.registry, data)
    second_config = setup.common / "web-b/config/agent-resources.json"
    write_json(second_config, {"skills": ["other-skills"]})
    assert main(setup.args) == 0
    assert (setup.common / "web-b/app/skills/demo/SKILL.md").read_bytes() == sdk.files["SKILL.md"]
    assert json.loads(second_config.read_text())["skills"] == ["other-skills"]
    assert "ocr" in json.loads(second_config.read_text())["mcp_servers"]
    assert len(sdk.details) == 1


def test_discovery_rejects_colliding_skill_names(setup, sdk):
    sdk.skill_list.append({"path": "other/demo", "repository_id": 43})
    assert main(setup.args) == 0
    assert not sdk.downloads
    assert not setup.skill.exists()


def test_no_published_version_does_not_download(setup, sdk):
    sdk.pages = {None: {"items": [], "next_page_token": None}}
    assert main(setup.args) == 0
    assert not sdk.downloads
    assert "ocr" in json.loads(setup.config.read_text())["mcp_servers"]


@pytest.mark.parametrize("failure_stage", [None, "skills", "download"])
def test_module_entrypoint_with_sdk_mocks(setup, sdk, monkeypatch, failure_stage):
    import runpy

    if failure_stage:
        sdk.errors[failure_stage] = HTTPError("503 platform unavailable")
    monkeypatch.delitem(sys.modules, "asset_sync.__main__", raising=False)
    monkeypatch.setattr(sys, "argv", ["asset_sync", *setup.args])
    with pytest.raises(SystemExit) as result:
        runpy.run_module("asset_sync", run_name="__main__")
    assert result.value.code == 0
    assert sdk.manifests == ([] if failure_stage == "skills" else [("42", "v2")])
    assert setup.skill.is_dir() is (failure_stage is None)


def test_snapshot_patterns_match_literal_file_names(setup, sdk):
    sdk.files["references/[template].md"] = b"template"
    assert main(setup.args) == 0
    assert (setup.skill / "references/[template].md").read_bytes() == b"template"
    assert "references/[[]template].md" in sdk.downloads[0]["allow_patterns"]


@pytest.mark.parametrize("environment,source_claim", [("formal", "opencode-formal-source-pvc"), ("reference", "opencode-source-pvc")])
def test_cronjob_uses_current_cli_arguments(environment, source_claim):
    import yaml

    from asset_sync.__main__ import _parser

    root = Path(__file__).resolve().parents[2]
    documents = list(yaml.safe_load_all((root / f"deploy/environments/{environment}/k8s/asset-sync.yaml").read_text(encoding="utf-8")))
    assert [document["kind"] for document in documents] == ["CronJob"]
    pod = documents[0]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert container["args"][:3] == ["python", "-m", "asset_sync"]
    args = _parser().parse_args(container["args"][3:])
    assert args.frontends == Path("/mnt/common/frontends.json")
    backend = list(yaml.safe_load_all((root / f"deploy/environments/{environment}/k8s/backend.yaml").read_text(encoding="utf-8")))
    control = next(doc for doc in backend if doc["kind"] == "Deployment")
    assert documents[0]["metadata"]["namespace"] == control["metadata"]["namespace"]
    assert pod["nodeSelector"] == control["spec"]["template"]["spec"]["nodeSelector"]
    containers = control["spec"]["template"]["spec"]["containers"]
    assert {item["image"] for item in containers} == {container["image"]}
    assert container["workingDir"] == "/mnt/source"
    assert {"name": "source", "mountPath": "/mnt/source", "readOnly": True} in container["volumeMounts"]
    source = next(volume for volume in pod["volumes"] if volume["name"] == "source")
    assert source["persistentVolumeClaim"] == {"claimName": source_claim, "readOnly": True}
