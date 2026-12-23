"""Kubernetes lifecycle for Pod-entry Agent Adapter buckets."""
from __future__ import annotations

import asyncio
import ssl
from dataclasses import dataclass
from pathlib import PurePosixPath

import httpx

from agent_backend.common import frontend_segment
from agent_backend.config import BucketConfig, ControlConfig
from agent_backend.file_io import file_io
from agent_backend.models import Identity, digest
from agent_backend.workspaces import workspace_path, workspace_volume_subpath
from container_up.mount_policy import individual_policy


def environment(config: BucketConfig, password: str) -> dict[str, str]:
    return {"ADAPTER_TOKEN": password, "MANAGED_BUCKET": config.model_dump_json(),
            "PYTHONPATH": "/mnt/source", "PYTHONDONTWRITEBYTECODE": "1"}



class BucketMissingError(RuntimeError):
    pass


@dataclass
class _APIConnectionPool:
    ca: str
    http: httpx.AsyncClient
    active: int = 0


class BucketManager:
    _WRITE_ATTEMPTS = 5

    def __init__(self, config: ControlConfig, db=None):
        self.config = config
        self.pool = config.bucket_pool
        self.db = db
        self._api: _APIConnectionPool | None = None

    def _runtime_options(self, bucket_id: str, frontend_id: str) -> dict:
        bucket = self.db.get("bucket", bucket_id) if self.db else None
        if bucket:
            if bucket["frontend_id"] != frontend_id:
                raise PermissionError("bucket frontend ownership mismatch")
            owner = Identity.model_validate(bucket["owner"]) if bucket["owner"] else None
            return {"behavior": bucket["behavior"], "owner": owner}
        return {}

    def runtime(self, bucket_id: str, frontend_id: str) -> BucketConfig:
        return self.config.deployment_for(frontend_id, bucket_id, **self._runtime_options(bucket_id, frontend_id))

    async def _load_runtime(self, bucket_id: str, frontend_id: str) -> BucketConfig:
        # Read the single-writer journal on the loop. Config validation resolves mounted paths.
        options = self._runtime_options(bucket_id, frontend_id)
        return await asyncio.to_thread(self.config.deployment_for, frontend_id, bucket_id, **options)

    @staticmethod
    def ownership(runtime: BucketConfig) -> dict:
        return {"opencode.io/frontend-id": runtime.frontend_id,
                "opencode.io/behavior": runtime.behavior,
                "opencode.io/owner": runtime.owner.identity_id if runtime.owner else ""}

    def check_ownership(self, metadata, runtime):
        actual = metadata.get("annotations", {})
        expected = self.ownership(runtime)
        if (metadata.get("labels", {}).get("bucket-id") != runtime.bucket_id
                or actual.get("opencode.io/frontend-id") != runtime.frontend_id
                or actual.get("opencode.io/behavior") != expected["opencode.io/behavior"]
                or actual.get("opencode.io/owner") != expected["opencode.io/owner"]):
            raise RuntimeError("Deployment ownership mismatch")

    @staticmethod
    def prepare_storage(runtime):
        paths = [runtime.state_root]
        if runtime.owner:
            paths.append(workspace_path(runtime.workspace_root, runtime.owner))
        for directory in paths:
            if directory.resolve() != directory.absolute():
                raise PermissionError("bucket storage cannot contain symbolic links")
            directory.mkdir(parents=True, exist_ok=True)

    async def request(self, method: str, path: str, **kwargs):
        # Projected credentials can rotate independently. Never store the token on the client.
        token = self.pool.token_file.read_text().strip()
        ca = self.pool.ca_file.read_text(encoding="ascii")
        previous = self._api
        if previous is None or previous.ca != ca:
            if not ca:  # An empty cadata argument would silently select the system trust store.
                raise ssl.SSLError("empty Kubernetes CA bundle")
            context = ssl.create_default_context(cadata=ca)
            # Bound idle sockets without imposing a new admission limit during recovery.
            self._api = _APIConnectionPool(ca, httpx.AsyncClient(
                base_url=self.pool.api_url, verify=context, timeout=30, trust_env=False,
                limits=httpx.Limits(max_connections=None, max_keepalive_connections=20)))
        pool = self._api
        pool.active += 1
        try:
            if previous is not None and previous is not pool and not previous.active:
                await previous.http.aclose()
            response = await pool.http.request(method, path, headers={"Authorization": "Bearer " + token}, **kwargs)
        finally:
            # A rotated pool may still be serving requests that started with the old CA.
            pool.active -= 1
            if pool is not self._api and not pool.active:
                await pool.http.aclose()
        if response.status_code not in {404, 409}:
            response.raise_for_status()
        return response

    async def close(self):
        pool, self._api = self._api, None
        if pool is not None and not pool.active:
            await pool.http.aclose()

    def deployment(self, bucket_id: str, frontend_id: str, password: str, *, runtime=None) -> dict:
        if frontend_id not in self.config.frontends:
            raise ValueError("bucket requires a registered frontend_id")
        frontend_id = frontend_segment(frontend_id)
        pool, runtime = self.pool, runtime or self.runtime(bucket_id, frontend_id)
        workspace_subpath = workspace_volume_subpath(runtime.workspace_root, frontend_id)
        labels = {"app": "opencode-bucket", "bucket-id": bucket_id}
        pod_labels = {**labels, "frontend-key": digest(frontend_id)[:16]}
        annotations = self.ownership(runtime)
        container = {
            "name": "adapter", "workingDir": "/mnt/source", "image": pool.image, "imagePullPolicy": pool.image_pull_policy,
            "command": ["python", "-m", "agent_adapter"],
            "args": [],
            "env": [{"name": key, "value": value} for key, value in environment(runtime, password).items()],
            "ports": [{"containerPort": runtime.adapter.port, "name": "adapter"}],
            "securityContext": {"privileged": True, "allowPrivilegeEscalation": True,
                                "readOnlyRootFilesystem": False},
            "resources": {"requests": {"cpu": "1", "memory": "1Gi"},
                          "limits": {"cpu": "4", "memory": "4Gi"}},
            "volumeMounts": [
                {"name": "data", "mountPath": "/data"},
                {"name": "workspace", "mountPath": str(PurePosixPath("/mnt/env") / workspace_subpath),
                 "subPath": str(workspace_subpath)},
                *[{"name": "source", "mountPath": str(PurePosixPath("/mnt/source") / directory),
                   "subPath": directory, "readOnly": True} for directory in runtime.adapter.source_dirs],
                {"name": "engine", "mountPath": "/opt/agent", "readOnly": True},
                {"name": "common", "mountPath": str(PurePosixPath(runtime.common_root.as_posix()) / frontend_id / "app"),
                 "subPath": frontend_id + "/app", "readOnly": True},
                {"name": "common", "mountPath": str(PurePosixPath(runtime.common_root.as_posix()) / frontend_id / "config"),
                 "subPath": frontend_id + "/config", "readOnly": True},
                {"name": "common", "mountPath": self.config.frontend_config_path.as_posix(),
                 "subPath": self.config.frontend_config_path.name, "readOnly": True},
                {"name": "tmp", "mountPath": "/tmp"}],
            "startupProbe": {"httpGet": self.probe(runtime, password),
                             "failureThreshold": max(30, pool.ready_timeout_seconds // 5), "periodSeconds": 5},
            "readinessProbe": {"httpGet": self.probe(runtime, password)},
            "livenessProbe": {"httpGet": self.probe(runtime, password)},
        }
        probes = pool.frontend_probes.get(frontend_id)
        if probes is not None:
            for name in ("startupProbe", "readinessProbe", "livenessProbe"):
                container[name]["timeoutSeconds"] = probes.timeout_seconds
            container["livenessProbe"]["failureThreshold"] = probes.liveness_failure_threshold
        deployment = {"apiVersion": "apps/v1", "kind": "Deployment",
                "metadata": {"name": bucket_id, "namespace": pool.namespace, "labels": pod_labels,
                             "annotations": annotations},
                "spec": {"replicas": 1, "strategy": {"type": "Recreate"},
                         "selector": {"matchLabels": labels}, "template": {
                             "metadata": {"labels": pod_labels, "annotations": annotations}, "spec": {
                                 "automountServiceAccountToken": False,
                                 "nodeSelector": pool.node_selector,
                                 "terminationGracePeriodSeconds": 45,
                                 "securityContext": {"runAsUser": 0, "runAsGroup": 0, "fsGroup": 0},
                                 "containers": [container], "volumes": [
                                     {"name": "data", "persistentVolumeClaim": {"claimName": pool.state_pvc}},
                                     {"name": "workspace", "persistentVolumeClaim": {"claimName": pool.data_pvc}},
                                     {"name": "source", "persistentVolumeClaim": {"claimName": pool.source_pvc, "readOnly": True}},
                                     {"name": "common", "persistentVolumeClaim": {"claimName": pool.common_pvc, "readOnly": True}},
                                     {"name": "engine", "hostPath": {"path": pool.engine_host_path, "type": "Directory"}},
                                     {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}},
                                 ]}}}}
        if runtime.behavior == "individual":
            self.individual_mounts(deployment, runtime)
        return deployment

    def individual_mounts(self, deployment, runtime):
        policy = individual_policy(runtime)
        pod = deployment["spec"]["template"]["spec"]
        container = pod["containers"][0]
        container["securityContext"] = {"privileged": False, "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]}, "readOnlyRootFilesystem": True,
            "seccompProfile": {"type": "RuntimeDefault"}}
        workspace = workspace_path(runtime.workspace_root, runtime.owner).as_posix()
        state = runtime.state_root.as_posix()
        access = policy["filesystem"]["workspace"]
        mounts = [m for m in container["volumeMounts"] if m["name"] not in {"data", "workspace"}
                  and m.get("subPath") != self.config.frontend_config_path.name]
        mounts.append({"name": "data", "mountPath": state,
                       "subPath": str(PurePosixPath(state).relative_to("/data"))})
        if access == "none":
            pod["volumes"].append({"name": "empty-workspace", "emptyDir": {}})
            mounts.append({"name": "empty-workspace", "mountPath": workspace, "readOnly": True})
        else:
            mounts.append({"name": "workspace", "mountPath": workspace,
                "subPath": str(PurePosixPath(workspace).relative_to("/mnt/env")), "readOnly": access == "read_only"})
        for mount in runtime.mounts:
            access = policy["filesystem"]["mounts"].get(mount.name, mount.access)
            if access == "none":
                continue
            source = runtime.common_root / mount.sub_path
            if source.resolve() != source.absolute():
                raise PermissionError("shared mount cannot contain symbolic links")
            # Separate volume aliases allow selected shared content to be writable while config stays read-only.
            name = "shared-" + mount.name
            pod["volumes"].append({"name": name, "persistentVolumeClaim": {"claimName": self.pool.common_pvc}})
            mounts.append({"name": name, "mountPath": mount.mount_path, "subPath": mount.sub_path,
                           "readOnly": access == "read_only"})
        container["volumeMounts"] = mounts

    @staticmethod
    def probe(config, password):
        return {"path": "/v1/health", "port": config.adapter.port,
                "httpHeaders": [{"name": "Authorization", "value": "Bearer " + password}]}

    async def endpoint(self, bucket_id: str, frontend_id: str, password: str) -> dict | None:
        response = await self.request("GET", f"/api/v1/namespaces/{self.pool.namespace}/pods",
            params={"labelSelector": f"app=opencode-bucket,bucket-id={bucket_id}"})
        response.raise_for_status()
        pods = [p for p in response.json()["items"] if not p["metadata"].get("deletionTimestamp")
                and p.get("status", {}).get("phase") == "Running" and p["status"].get("podIP")]
        if len(pods) != 1:
            return None
        pod = pods[0]
        runtime = await self._load_runtime(bucket_id, frontend_id)
        self.check_ownership(pod["metadata"], runtime)
        ip = pod["status"]["podIP"]
        if ":" in ip:
            ip = "[" + ip + "]"
        # A running Pod may still use the previous port after the frontend config changes.
        container = next((c for c in pod["spec"]["containers"] if c["name"] == "adapter"), None)
        if container is None:
            return None
        port = next(p["containerPort"] for p in container["ports"] if p["name"] == "adapter")
        return {"url": f"http://{ip}:{port}", "token": password,
                "generation": pod["metadata"]["uid"]}

    async def exists(self, bucket_id: str, frontend_id: str) -> bool:
        return await self.desired_replicas(bucket_id, frontend_id) is not None

    async def desired_replicas(self, bucket_id: str, frontend_id: str) -> int | None:
        path = f"/apis/apps/v1/namespaces/{self.pool.namespace}/deployments/{bucket_id}"
        response = await self.request("GET", path)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        deployment = response.json()
        metadata = deployment["metadata"]
        self.check_ownership(metadata, await self._load_runtime(bucket_id, frontend_id))
        return None if metadata.get("deletionTimestamp") else deployment["spec"]["replicas"]

    async def wait_stopped(self, bucket_id: str) -> None:
        async with asyncio.timeout(self.pool.ready_timeout_seconds):
            while True:
                response = await self.request("GET", f"/api/v1/namespaces/{self.pool.namespace}/pods",
                    params={"labelSelector": f"app=opencode-bucket,bucket-id={bucket_id}"})
                response.raise_for_status()
                if not response.json().get("items"):
                    return
                await asyncio.sleep(0.5)

    async def ensure(self, bucket_id: str, frontend_id: str, password: str, *, allow_create: bool = True) -> None:
        runtime = await self._load_runtime(bucket_id, frontend_id)
        if runtime.behavior == "individual":
            await file_io(self.prepare_storage, runtime)

        async def manifest():
            # Individual mounts read permissions and validate shared paths on each build.
            return await asyncio.to_thread(self.deployment, bucket_id, frontend_id, password, runtime=runtime)

        collection = f"/apis/apps/v1/namespaces/{self.pool.namespace}/deployments"
        for attempt in range(self._WRITE_ATTEMPTS):
            response = await self.request("GET", collection + "/" + bucket_id)
            if response.status_code == 404:
                if not allow_create:
                    raise BucketMissingError(bucket_id)
                response = await self.request("POST", collection, json=await manifest())
                if response.status_code == 409:
                    response = await self.request("GET", collection + "/" + bucket_id)
            response.raise_for_status()
            current = response.json()
            if current.get("metadata", {}).get("deletionTimestamp"):
                raise BucketMissingError(bucket_id)
            if current.get("metadata", {}).get("labels", {}).get("bucket-id") != bucket_id:
                raise RuntimeError("existing Deployment is not owned by this bucket")
            owner = current.get("metadata", {}).get("annotations", {}).get("opencode.io/frontend-id")
            if owner != frontend_id:
                raise RuntimeError("existing Deployment belongs to another frontend")
            self.check_ownership(current["metadata"], runtime)
            desired = await manifest()
            desired["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
            response = await self.request("PUT", collection + "/" + bucket_id, json=desired)
            if not await self._retry_conflict(response, attempt):
                break
        try:
            await self.scale(bucket_id, 1)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise BucketMissingError(bucket_id) from exc
            raise

    async def _retry_conflict(self, response: httpx.Response, attempt: int) -> bool:
        if response.status_code == 409 and attempt + 1 < self._WRITE_ATTEMPTS:
            # Re-read and rebuild the write on the next attempt; stale RVs cannot be replayed.
            await asyncio.sleep(0.1 * 2 ** attempt)
            return True
        response.raise_for_status()
        return False

    async def scale(self, bucket_id: str, replicas: int) -> None:
        path = f"/apis/apps/v1/namespaces/{self.pool.namespace}/deployments/{bucket_id}/scale"
        for attempt in range(self._WRITE_ATTEMPTS):
            response = await self.request("GET", path)
            if response.status_code == 404 and replicas == 0:
                return
            response.raise_for_status()
            scale = response.json()
            scale["spec"]["replicas"] = replicas
            response = await self.request("PUT", path, json=scale)
            if not await self._retry_conflict(response, attempt):
                break
        if replicas == 0:
            # Do not reuse its ID/state directory while the old writer is still terminating.
            async with asyncio.timeout(self.pool.ready_timeout_seconds):
                while True:
                    response = await self.request("GET", path.removesuffix("/scale"))
                    if response.status_code == 404:
                        return
                    response.raise_for_status()
                    if response.json().get("status", {}).get("replicas", 0) == 0:
                        pods = await self.request("GET", f"/api/v1/namespaces/{self.pool.namespace}/pods",
                                                  params={"labelSelector": f"app=opencode-bucket,bucket-id={bucket_id}"})
                        pods.raise_for_status()
                        if not pods.json().get("items"):
                            return
                    await asyncio.sleep(0.5)
