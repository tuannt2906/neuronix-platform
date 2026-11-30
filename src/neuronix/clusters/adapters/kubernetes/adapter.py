"""The Kubernetes cluster adapter (vanilla Kubernetes, RKE2, k3s, kind).

Uses server-side apply with field manager ``neuronix-controller``. It never reads the platform
database and knows nothing about deployment states: it applies, observes and deletes objects.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from neuronix.clusters.adapters.kubernetes.client import KubeApi
from neuronix.clusters.adapters.kubernetes.render import (
    ENGINE,
    FETCHER,
    L_DEPLOYMENT,
    L_GENERATION,
    L_NAME,
    MANAGED,
    Rendered,
    remote_url,
    render_workload,
    resource_name,
    template_state,
)
from neuronix.clusters.domain import (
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
from neuronix.core.errors import PlatformError
from neuronix.runtimes.domain import ImageRef, WorkloadSpec

ApiProvider = Callable[[], Awaitable[KubeApi]]
_PULL_ERRORS = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull"}
_MAX_MESSAGE = 300


def _managed_selector(deployment_id: str | None = None) -> str:
    parts = [f"{MANAGED}=neuronix"]
    if deployment_id:
        parts.append(f"{L_DEPLOYMENT}={deployment_id}")
    return ",".join(parts)


def _msg(text: str | None) -> str:
    return (text or "")[:_MAX_MESSAGE]


def pod_conditions(pod: dict[str, Any]) -> list[Condition]:
    """Normalise what is wrong with one pod (nothing secret: only Kubernetes' own messages)."""
    out: list[Condition] = []
    status = pod.get("status", {})
    if status.get("reason") == "Evicted":
        out.append(Condition(Reason.EVICTED, _msg(status.get("message"))))
    for c in status.get("conditions", []):
        unschedulable = (
            c.get("type") == "PodScheduled"
            and c.get("status") == "False"
            and c.get("reason") == "Unschedulable"
        )
        if unschedulable:
            out.append(Condition(Reason.UNSCHEDULABLE, _msg(c.get("message"))))
    for st in status.get("initContainerStatuses", []):
        if st.get("name") != FETCHER:
            continue
        state = st.get("state", {})
        waiting, terminated = state.get("waiting"), state.get("terminated")
        if "running" in state:
            out.append(Condition(Reason.FETCHING_ARTIFACT, "downloading model weights"))
        elif waiting and waiting.get("reason") in _PULL_ERRORS:
            out.append(Condition(Reason.IMAGE_PULL_ERROR, _msg(waiting.get("message"))))
        elif waiting and waiting.get("reason") == "CrashLoopBackOff":
            out.append(Condition(Reason.ARTIFACT_FETCH_ERROR, "the model fetcher keeps failing"))
        elif terminated and terminated.get("exitCode") not in (0, None):
            out.append(
                Condition(
                    Reason.ARTIFACT_FETCH_ERROR, f"model fetcher exited {terminated['exitCode']}"
                )
            )
    for st in status.get("containerStatuses", []):
        if st.get("name") != ENGINE:
            continue
        state, last = st.get("state", {}), st.get("lastState", {})
        waiting, terminated = state.get("waiting"), state.get("terminated")
        last_term = last.get("terminated")
        if waiting and waiting.get("reason") in _PULL_ERRORS:
            out.append(Condition(Reason.IMAGE_PULL_ERROR, _msg(waiting.get("message"))))
        elif waiting and waiting.get("reason") == "CreateContainerConfigError":
            out.append(Condition(Reason.INVALID_SPEC, _msg(waiting.get("message"))))
        elif (terminated or {}).get("reason") == "OOMKilled" or (
            waiting and (last_term or {}).get("reason") == "OOMKilled"
        ):
            out.append(Condition(Reason.OOM_KILLED, "the engine ran out of memory"))
        elif waiting and waiting.get("reason") == "CrashLoopBackOff":
            code = (last_term or {}).get("exitCode")
            out.append(Condition(Reason.CRASH_LOOP, f"the engine keeps crashing (exit {code})"))
        elif terminated and terminated.get("exitCode") not in (0, None):
            out.append(Condition(Reason.CRASH_LOOP, f"the engine exited {terminated['exitCode']}"))
    return out


def _is_ready(pod: dict[str, Any]) -> bool:
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in pod.get("status", {}).get("conditions", [])
    )


def _engine_running(pod: dict[str, Any]) -> bool:
    return any(
        st.get("name") == ENGINE and "running" in st.get("state", {})
        for st in pod.get("status", {}).get("containerStatuses", [])
    )


class KubernetesClusterAdapter:
    kind = "kubernetes"

    def __init__(
        self,
        profile: ClusterProfile,
        api: KubeApi | ApiProvider,
        *,
        fetcher_image: ImageRef | None = None,
    ) -> None:
        assert profile.spec.namespaces is not None
        self.profile = profile
        self._ns = profile.spec.namespaces.workloads
        self._api: KubeApi | None = api if isinstance(api, KubeApi) else None
        self._provider: ApiProvider | None = None if isinstance(api, KubeApi) else api
        self._lock = asyncio.Lock()
        self._fetcher_image = fetcher_image

    async def _kube(self) -> KubeApi:
        if self._api is None:
            async with self._lock:
                if self._api is None:
                    assert self._provider is not None
                    try:
                        self._api = await self._provider()
                    except PlatformError as exc:
                        # A missing secret or a bad kubeconfig makes this cluster unusable, not the
                        # platform: report it like an unreachable cluster, and retry next pass (the
                        # failure is not cached, so a corrected Secret recovers on its own).
                        raise ClusterUnavailable(exc.message) from exc
        return self._api

    # ------------------------------------------------------------------ paths
    def _deployments(self, name: str | None = None) -> str:
        base = f"/apis/apps/v1/namespaces/{self._ns}/deployments"
        return f"{base}/{name}" if name else base

    def _services(self, name: str) -> str:
        return f"/api/v1/namespaces/{self._ns}/services/{name}"

    def _pdb(self, name: str) -> str:
        return f"/apis/policy/v1/namespaces/{self._ns}/poddisruptionbudgets/{name}"

    def _route(self, kind: str, name: str) -> str:
        if kind == "Ingress":
            return f"/apis/networking.k8s.io/v1/namespaces/{self._ns}/ingresses/{name}"
        return f"/apis/gateway.networking.k8s.io/v1/namespaces/{self._ns}/httproutes/{name}"

    def _pods(self) -> str:
        return f"/api/v1/namespaces/{self._ns}/pods"

    # ------------------------------------------------------------- connectivity
    async def check_connectivity(self) -> ClusterHealth:
        try:
            api = await self._kube()
            version = await api.get("/version")
            review = await api.post(
                "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
                {
                    "apiVersion": "authorization.k8s.io/v1",
                    "kind": "SelfSubjectAccessReview",
                    "spec": {
                        "resourceAttributes": {
                            "namespace": self._ns,
                            "verb": "create",
                            "group": "apps",
                            "resource": "deployments",
                        }
                    },
                },
            )
        except ClusterUnavailable as exc:
            return ClusterHealth(False, exc.message)
        allowed = bool(review.get("status", {}).get("allowed"))
        detail = (
            "kubernetes" if allowed else f"reachable, but may not manage deployments in {self._ns}"
        )
        return ClusterHealth(allowed, detail, (version or {}).get("gitVersion"))

    # -------------------------------------------------------------------- apply
    async def apply(self, spec: WorkloadSpec, ref: WorkloadRef) -> ApplyResult:
        api = await self._kube()
        name = resource_name(ref.deployment_id)
        before = await api.get(self._deployments(name))
        rendered = render_workload(
            spec,
            ref,
            self.profile,
            fetcher_image=self._fetcher_image,
            previous=template_state(before),
        )
        await api.apply(self._services(rendered.name), rendered.service)
        created, applied = await api.apply(self._deployments(rendered.name), rendered.deployment)
        await self._apply_optional(api, rendered)
        changed = created or (
            (before or {}).get("metadata", {}).get("generation")
            != applied.get("metadata", {}).get("generation")
        )
        return ApplyResult(created=created, changed=changed)

    async def _apply_optional(self, api: KubeApi, rendered: Rendered) -> None:
        if rendered.pdb is not None:
            await api.apply(self._pdb(rendered.name), rendered.pdb)
        else:
            await api.delete(self._pdb(rendered.name))  # scaled down to one replica
        if rendered.route is not None:
            await api.apply(self._route(rendered.route["kind"], rendered.name), rendered.route)

    # ------------------------------------------------------------------ observe
    async def _pods_of(self, api: KubeApi, ref: WorkloadRef) -> list[dict[str, Any]]:
        pods = await api.list(self._pods(), _managed_selector(ref.deployment_id))
        return [p for p in pods if not p.get("metadata", {}).get("deletionTimestamp")]

    async def observe(self, ref: WorkloadRef) -> WorkloadObservation:
        api = await self._kube()
        name = resource_name(ref.deployment_id)
        deployment = await api.get(self._deployments(name))
        if deployment is None:
            return WorkloadObservation(exists=False)
        pods = await self._pods_of(api, ref)
        pod_generations = [
            int(p["metadata"]["labels"][L_GENERATION])
            for p in pods
            if L_GENERATION in p.get("metadata", {}).get("labels", {})
        ]
        template_generation = int(
            deployment["spec"]["template"]["metadata"]["labels"].get(L_GENERATION, 0)
        )
        # Pods carry the generation at which their template last changed; the Deployment's
        # annotation is the latest applied generation. Once every pod runs the current template
        # the latest generation is rolled out; until then the oldest pod's generation is reported.
        latest = int(deployment["metadata"].get("annotations", {}).get(L_GENERATION, 0))
        rolled_out = all(g == template_generation for g in pod_generations)
        generation_applied = latest if rolled_out else min(pod_generations)
        conditions: list[Condition] = []
        seen: set[Reason] = set()
        for pod in pods:
            for c in pod_conditions(pod):
                if c.reason not in seen:
                    seen.add(c.reason)
                    conditions.append(c)
        return WorkloadObservation(
            exists=True,
            desired_replicas=int(deployment["spec"].get("replicas", 0)),
            scheduled=sum(1 for p in pods if p.get("spec", {}).get("nodeName")),
            running=sum(1 for p in pods if _engine_running(p)),
            ready=sum(1 for p in pods if _is_ready(p)),
            generation_applied=generation_applied,
            conditions=tuple(conditions),
        )

    async def endpoints(self, ref: WorkloadRef) -> list[EndpointAddress]:
        api = await self._kube()
        ready = [p for p in await self._pods_of(api, ref) if _is_ready(p)]
        if not ready:
            return []
        name = resource_name(ref.deployment_id)
        if self.profile.spec.exposure.mode != "service-dns":
            # one stable address; the spoke's ingress balances over the pods
            return [EndpointAddress(replica=name, url=remote_url(self.profile, name))]
        deployment = await api.get(self._deployments(name))
        port = _http_port(deployment)
        return [
            EndpointAddress(
                replica=p["metadata"]["name"], url=f"http://{p['status']['podIP']}:{port}"
            )
            for p in ready
            if p.get("status", {}).get("podIP")
        ]

    # ------------------------------------------------------------------- delete
    async def delete(self, ref: WorkloadRef) -> DeleteResult:
        api = await self._kube()
        name = resource_name(ref.deployment_id)
        existed = await api.delete(self._deployments(name))
        await api.delete(self._services(name))
        await api.delete(self._pdb(name))
        if self.profile.spec.exposure.mode == "ingress":
            await api.delete(self._route("Ingress", name))
        elif self.profile.spec.exposure.mode == "gateway-api":
            await api.delete(self._route("HTTPRoute", name))
        return DeleteResult(already_absent=not existed)

    # ---------------------------------------------------------------- inventory
    async def gpu_inventory(self) -> GpuInventory:
        api = await self._kube()
        nodes = await api.list("/api/v1/nodes")
        pods = await api.list(self._pods(), _managed_selector())
        classes = []
        for gpu in self.profile.spec.gpu_classes:
            if gpu.resource_name == "none":
                classes.append(GpuClassInventory(gpu.name, total=None))
                continue
            matching = [
                n
                for n in nodes
                if all(
                    n.get("metadata", {}).get("labels", {}).get(k) == v
                    for k, v in gpu.node_selector.items()
                )
            ]
            total = sum(
                int(n.get("status", {}).get("allocatable", {}).get(gpu.resource_name, 0))
                for n in matching
            )
            used = sum(
                int(c.get("resources", {}).get("limits", {}).get(gpu.resource_name, 0))
                for p in pods
                if p.get("status", {}).get("phase") in ("Pending", "Running")
                for c in p.get("spec", {}).get("containers", [])
            )  # what Neuronix workloads hold; other tenants' usage is not visible to this role
            classes.append(
                GpuClassInventory(gpu.name, total=total, allocated=used, nodes=len(matching))
            )
        return GpuInventory(tuple(classes))

    async def list_managed(self) -> list[WorkloadRef]:
        api = await self._kube()
        items = await api.list(self._deployments(), _managed_selector())
        refs = []
        for d in items:
            labels = d["metadata"].get("labels", {})
            dep_id = labels.get(L_DEPLOYMENT)
            if dep_id:
                refs.append(WorkloadRef(dep_id, labels.get(L_NAME, dep_id), self.profile.name))
        return refs

    async def aclose(self) -> None:
        if self._api is not None:
            await self._api.aclose()


def _http_port(deployment: dict[str, Any] | None) -> int:
    for c in (
        (deployment or {}).get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    ):
        for port in c.get("ports", []):
            if port.get("name") == "http":
                return int(port["containerPort"])
    return 8000
