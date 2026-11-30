"""Docker Engine adapter: one container per replica on a single host.

For development and single-GPU hosts only (no HA, no scheduling across machines). It talks to the
Docker Engine API directly over the unix socket, so it adds no dependency.

Model weights are fetched by a one-shot *fetcher* container (the platform image running
``neuronix model-fetch``) into a named volume that the engine container mounts read-only.
``apply`` is level-triggered and idempotent: each call moves the host one step closer to the spec
(fetch, then create the engines), which is why the controller calls it on every reconcile while a
deployment is not yet running.
"""

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from neuronix.clusters.domain import (
    ApplyError,
    ApplyResult,
    ClusterHealth,
    ClusterUnavailable,
    Condition,
    DeleteResult,
    EndpointAddress,
    GpuClassInventory,
    GpuInventory,
    Reason,
    WorkloadObservation,
    WorkloadRef,
)
from neuronix.clusters.profile import ClusterProfile
from neuronix.runtimes.domain import ImageRef, WorkloadSpec

MANAGED = "app.kubernetes.io/managed-by"
L_DEPLOYMENT = "neuronix.io/deployment-id"
L_GENERATION = "neuronix.io/generation"
L_REPLICA = "neuronix.io/replica"
L_ROLE = "neuronix.io/role"
L_CLUSTER = "neuronix.io/cluster"
L_HEALTH = "neuronix.io/health-path"
L_PORT = "neuronix.io/http-port"
L_GPUS = "neuronix.io/gpus"
L_NAME = "neuronix.io/name"
L_REPLICAS = "neuronix.io/replicas"
MODEL_DIR = "/models"


@dataclass(frozen=True)
class FetcherConfig:
    """How to run ``neuronix model-fetch`` (image plus the S3 environment it needs)."""

    image: ImageRef
    env: dict[str, str] = field(default_factory=dict)


class DockerClusterAdapter:
    kind = "docker"

    def __init__(
        self,
        profile: ClusterProfile,
        *,
        client: httpx.AsyncClient | None = None,
        probe_client: httpx.AsyncClient | None = None,
        fetcher: FetcherConfig | None = None,
    ) -> None:
        self.profile = profile
        self._cfg = profile.spec.docker
        self._http = client or httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=self._cfg.socket),
            base_url="http://docker",
            timeout=60.0,
        )
        self._probe = probe_client or httpx.AsyncClient(timeout=3.0)
        self._fetcher = fetcher

    # ------------------------------------------------------------------ plumbing
    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ClusterUnavailable("the Docker engine is unreachable") from exc

    async def _containers(
        self, deployment_id: str | None = None, role: str | None = None
    ) -> list[dict[str, Any]]:
        labels = [f"{MANAGED}=neuronix", f"{L_CLUSTER}={self.profile.name}"]
        if deployment_id:
            labels.append(f"{L_DEPLOYMENT}={deployment_id}")
        if role:
            labels.append(f"{L_ROLE}={role}")
        r = await self._call(
            "GET",
            "/containers/json",
            params={"all": "true", "filters": json.dumps({"label": labels})},
        )
        r.raise_for_status()
        return list(r.json())

    async def _inspect(self, container_id: str) -> dict[str, Any]:
        r = await self._call("GET", f"/containers/{container_id}/json")
        r.raise_for_status()
        return dict(r.json())

    async def _remove(self, container_id: str) -> None:
        r = await self._call(
            "DELETE", f"/containers/{container_id}", params={"force": "true", "v": "false"}
        )
        if r.status_code not in (204, 404):
            r.raise_for_status()

    async def _ensure_network(self) -> None:
        name = self._cfg.network
        if not name:
            return
        if (await self._call("GET", f"/networks/{name}")).status_code == 404:
            r = await self._call(
                "POST", "/networks/create", json={"Name": name, "CheckDuplicate": True}
            )
            if r.status_code not in (201, 409):
                r.raise_for_status()

    async def _ensure_image(self, image: str) -> None:
        if (await self._call("GET", f"/images/{image}/json")).status_code == 200:
            return
        repo, _, tag = image.rpartition(":")
        r = await self._call(
            "POST", "/images/create", params={"fromImage": repo, "tag": tag}, timeout=1800.0
        )
        failure = None if r.status_code == 200 else r.text[:200]
        for line in r.text.splitlines():  # the pull is a JSON stream; errors appear inline
            try:
                if "error" in json.loads(line):
                    failure = json.loads(line)["error"]
            except ValueError:
                continue
        if failure:
            raise ApplyError(Reason.IMAGE_PULL_ERROR, f"cannot pull {image}: {failure}")

    def _image(self, ref: ImageRef) -> str:
        return ref.render(self.profile.spec.images.registry)

    def _name(self, ref: WorkloadRef, index: int) -> str:
        return f"nx-{ref.deployment_id}-{index}"

    def _base_labels(self, ref: WorkloadRef, role: str) -> dict[str, str]:
        return {
            MANAGED: "neuronix",
            L_CLUSTER: self.profile.name,
            L_DEPLOYMENT: ref.deployment_id,
            L_ROLE: role,
        }

    # --------------------------------------------------------------------- apply
    async def apply(self, spec: WorkloadSpec, ref: WorkloadRef) -> ApplyResult:
        await self._ensure_network()
        if spec.model_source is not None and not await self._model_ready(spec, ref):
            return ApplyResult(pending=True)  # fetching: the controller applies again next pass
        existing = {
            int(c["Labels"].get(L_REPLICA, -1)): c
            for c in await self._containers(ref.deployment_id, "engine")
        }
        created = changed = False
        for i in range(spec.replicas):
            current = existing.pop(i, None)
            if current and current["Labels"].get(L_GENERATION) == str(spec.generation):
                continue
            if current:
                await self._remove(current["Id"])
            await self._create_engine(spec, ref, i)
            created, changed = created or current is None, True
        for stale in existing.values():  # scaled down
            await self._remove(stale["Id"])
            changed = True
        return ApplyResult(created=created, changed=changed)

    async def _model_ready(self, spec: WorkloadSpec, ref: WorkloadRef) -> bool:
        assert spec.model_source is not None
        if self._fetcher is None:
            raise ApplyError(
                Reason.INVALID_SPEC, "the docker adapter has no model fetcher configured"
            )
        volume = f"nx-model-{spec.model_source.version_id}"
        fetchers = await self._containers(ref.deployment_id, "fetcher")
        if not fetchers:
            image = self._image(self._fetcher.image)
            await self._ensure_image(image)
            await self._call("POST", "/volumes/create", json={"Name": volume})
            body = {
                "Image": image,
                "Cmd": [
                    "model-fetch",
                    spec.model_source.artifact_uri,
                    MODEL_DIR,
                    "--digest",
                    spec.model_source.digest or "",
                ],
                "Env": [f"{k}={v}" for k, v in self._fetcher.env.items()],
                "Labels": self._base_labels(ref, "fetcher"),
                "HostConfig": {
                    "Binds": [f"{volume}:{MODEL_DIR}"],
                    "NetworkMode": self._cfg.network or "default",
                },
            }
            r = await self._call(
                "POST",
                "/containers/create",
                params={"name": f"nx-fetch-{ref.deployment_id}"},
                json=body,
            )
            r.raise_for_status()
            (await self._call("POST", f"/containers/{r.json()['Id']}/start")).raise_for_status()
            return False
        state = (await self._inspect(fetchers[0]["Id"]))["State"]
        return not state["Running"] and state.get("ExitCode") == 0

    async def _create_engine(self, spec: WorkloadSpec, ref: WorkloadRef, index: int) -> None:
        image = self._image(spec.image)
        await self._ensure_image(image)
        port = f"{spec.http_port}/tcp"
        labels = {
            **self._base_labels(ref, "engine"),
            L_GENERATION: str(spec.generation),
            L_REPLICA: str(index),
            L_HEALTH: spec.probes.readiness.path,
            L_PORT: str(spec.http_port),
            L_GPUS: str(spec.resources.gpu_count),
            L_NAME: spec.name,
            L_REPLICAS: str(spec.replicas),
            **spec.labels,
        }
        host: dict[str, Any] = {"RestartPolicy": {"Name": "no"}}
        if self._cfg.network:
            host["NetworkMode"] = self._cfg.network
        if self._cfg.endpoint_mode == "host-port":
            host["PortBindings"] = {port: [{"HostIp": "127.0.0.1", "HostPort": ""}]}
        if spec.resources.gpu_count > 0:
            host["DeviceRequests"] = [
                {"Driver": "", "Count": spec.resources.gpu_count, "Capabilities": [["gpu"]]}
            ]
        if spec.resources.shm_size and spec.resources.shm_size.endswith("Gi"):
            host["ShmSize"] = int(float(spec.resources.shm_size[:-2]) * 1024**3)
        if spec.model_source is not None:
            host["Binds"] = [
                f"nx-model-{spec.model_source.version_id}:{spec.model_source.mount_path}:ro"
            ]
        body: dict[str, Any] = {
            "Image": image,
            "Cmd": list(spec.args),
            "Env": [f"{k}={v}" for k, v in spec.env],
            "Labels": labels,
            "ExposedPorts": {port: {}},
            "HostConfig": host,
            "StopTimeout": spec.termination_grace_seconds,
        }
        if spec.command:
            body["Entrypoint"] = list(spec.command)
        r = await self._call(
            "POST", "/containers/create", params={"name": self._name(ref, index)}, json=body
        )
        if r.status_code == 409:  # a leftover with this name (earlier generation): replace it
            await self._remove(self._name(ref, index))
            r = await self._call(
                "POST", "/containers/create", params={"name": self._name(ref, index)}, json=body
            )
        if r.status_code >= 400:
            raise ApplyError(Reason.INVALID_SPEC, f"docker refused the container: {r.text[:200]}")
        (await self._call("POST", f"/containers/{r.json()['Id']}/start")).raise_for_status()

    # ------------------------------------------------------------------- observe
    async def observe(self, ref: WorkloadRef) -> WorkloadObservation:
        engines = await self._containers(ref.deployment_id, "engine")
        conditions: list[Condition] = []
        messages: list[str] = []
        for f in await self._containers(ref.deployment_id, "fetcher"):
            state = (await self._inspect(f["Id"]))["State"]
            if state["Running"]:
                conditions.append(Condition(Reason.FETCHING_ARTIFACT, "downloading model weights"))
            elif state.get("ExitCode") not in (0, None):
                conditions.append(
                    Condition(Reason.ARTIFACT_FETCH_ERROR, f"fetcher exited {state['ExitCode']}")
                )
        if not engines:
            return WorkloadObservation(exists=bool(conditions), conditions=tuple(conditions))

        running = ready = 0
        generations: list[int] = []
        for c in engines:
            info = await self._inspect(c["Id"])
            labels = info["Config"]["Labels"]
            generations.append(int(labels.get(L_GENERATION, 0)))
            state = info["State"]
            if state["Running"]:
                running += 1
                url = await self._url(info)
                if url and await self._healthy(url + labels.get(L_HEALTH, "/health")):
                    ready += 1
            elif state.get("Status") == "exited":
                reason = Reason.OOM_KILLED if state.get("OOMKilled") else Reason.CRASH_LOOP
                conditions.append(
                    Condition(reason, f"container exited with code {state.get('ExitCode')}")
                )
                messages.append(
                    f"{info['Name'].lstrip('/')}: {state.get('Status')} ({state.get('ExitCode')})"
                )
        desired = int(engines[0]["Labels"].get(L_REPLICAS, len(engines)))
        return WorkloadObservation(
            exists=True,
            desired_replicas=desired,
            scheduled=len(engines),
            running=running,
            ready=ready,
            generation_applied=min(generations),
            conditions=tuple(conditions),
            messages=tuple(messages),
        )

    async def _url(self, info: dict[str, Any]) -> str | None:
        labels = info["Config"]["Labels"]
        port = labels.get(L_PORT, "8000")
        if self._cfg.endpoint_mode == "host-port":
            bindings = (info["NetworkSettings"]["Ports"] or {}).get(f"{port}/tcp") or []
            return f"http://127.0.0.1:{bindings[0]['HostPort']}" if bindings else None
        return f"http://{info['Name'].lstrip('/')}:{port}"

    async def _healthy(self, url: str) -> bool:
        try:
            return (await self._probe.get(url)).status_code == 200
        except httpx.HTTPError:
            return False

    async def endpoints(self, ref: WorkloadRef) -> list[EndpointAddress]:
        found: list[EndpointAddress] = []
        for c in await self._containers(ref.deployment_id, "engine"):
            info = await self._inspect(c["Id"])
            if not info["State"]["Running"]:
                continue
            url = await self._url(info)
            health = info["Config"]["Labels"].get(L_HEALTH, "/health")
            if url and await self._healthy(url + health):
                found.append(EndpointAddress(replica=info["Name"].lstrip("/"), url=url))
        return found

    # -------------------------------------------------------------------- delete
    async def delete(self, ref: WorkloadRef) -> DeleteResult:
        containers = await self._containers(ref.deployment_id)
        for c in containers:
            await self._remove(c["Id"])
        return DeleteResult(already_absent=not containers)

    async def check_connectivity(self) -> ClusterHealth:
        try:
            r = await self._http.get("/version")
            r.raise_for_status()
        except httpx.HTTPError:
            return ClusterHealth(False, "the Docker engine is unreachable")
        return ClusterHealth(True, "docker", r.json().get("Version"))

    async def gpu_inventory(self) -> GpuInventory:
        used: dict[str, int] = {}
        for c in await self._containers(role="engine"):
            if c.get("State") == "running":
                gpus = int(c["Labels"].get(L_GPUS, 0))
                if gpus:
                    used["*"] = used.get("*", 0) + gpus
        classes = [
            GpuClassInventory(g.name, total=None, allocated=used.get("*", 0))
            for g in self.profile.spec.gpu_classes[:1]
        ]
        return GpuInventory(tuple(classes))

    async def list_managed(self) -> list[WorkloadRef]:
        refs: dict[str, WorkloadRef] = {}
        for c in await self._containers(role="engine"):
            dep = c["Labels"][L_DEPLOYMENT]
            refs.setdefault(dep, WorkloadRef(dep, c["Labels"].get(L_NAME, dep), self.profile.name))
        return list(refs.values())

    async def aclose(self) -> None:
        await asyncio.gather(self._http.aclose(), self._probe.aclose())
