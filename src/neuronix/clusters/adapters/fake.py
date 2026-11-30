"""A scriptable in-memory cluster for controller and end-to-end tests.

State is driven explicitly (``fake.run(name, ready=2)``) rather than by time, so state-machine
tests are deterministic and need no sleeping.
"""

from dataclasses import dataclass, field, replace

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
from neuronix.runtimes.domain import WorkloadSpec


@dataclass
class FakeWorkload:
    spec: WorkloadSpec
    ref: WorkloadRef
    scheduled: int = 0
    running: int = 0
    ready: int = 0
    conditions: tuple[Condition, ...] = ()
    generation_applied: int = 0
    urls: list[str] | None = None  # base URLs of ready replicas; defaults to fake hostnames


@dataclass
class FakeClusterAdapter:
    profile: ClusterProfile
    kind: str = "fake"
    workloads: dict[str, FakeWorkload] = field(default_factory=dict)  # by deployment id
    unavailable: bool = False
    apply_error: ApplyError | None = None
    apply_calls: int = 0
    delete_calls: int = 0
    inventory: tuple[GpuClassInventory, ...] = ()

    def _guard(self) -> None:
        if self.unavailable:
            raise ClusterUnavailable("fake cluster is unreachable")

    # --- scripting helpers used by tests -------------------------------------------------
    def run(
        self,
        deployment_id: str,
        *,
        scheduled: int | None = None,
        running: int | None = None,
        ready: int | None = None,
        conditions: tuple[Condition, ...] | None = None,
        urls: list[str] | None = None,
    ) -> None:
        w = self.workloads[deployment_id]
        if scheduled is not None:
            w.scheduled = scheduled
        if running is not None:
            w.running = running
        if ready is not None:
            w.ready = ready
        if conditions is not None:
            w.conditions = conditions
        if urls is not None:
            w.urls = urls

    # --- ClusterAdapter ------------------------------------------------------------------
    async def check_connectivity(self) -> ClusterHealth:
        if self.unavailable:
            return ClusterHealth(False, "unreachable")
        return ClusterHealth(True, "fake", "fake-1")

    async def apply(self, spec: WorkloadSpec, ref: WorkloadRef) -> ApplyResult:
        self._guard()
        self.apply_calls += 1
        if self.apply_error is not None:
            raise self.apply_error
        existing = self.workloads.get(ref.deployment_id)
        if existing is None:
            self.workloads[ref.deployment_id] = FakeWorkload(
                spec=spec, ref=ref, generation_applied=spec.generation
            )
            return ApplyResult(created=True, changed=True)
        if existing.spec == spec:
            return ApplyResult()
        existing.spec = spec
        existing.generation_applied = spec.generation
        return ApplyResult(changed=True)

    async def observe(self, ref: WorkloadRef) -> WorkloadObservation:
        self._guard()
        w = self.workloads.get(ref.deployment_id)
        if w is None:
            return WorkloadObservation(exists=False)
        return WorkloadObservation(
            exists=True,
            desired_replicas=w.spec.replicas,
            scheduled=w.scheduled,
            running=w.running,
            ready=w.ready,
            generation_applied=w.generation_applied,
            conditions=w.conditions,
        )

    async def endpoints(self, ref: WorkloadRef) -> list[EndpointAddress]:
        self._guard()
        w = self.workloads.get(ref.deployment_id)
        if w is None or w.ready == 0:
            return []
        urls = (
            w.urls
            if w.urls is not None
            else [f"http://{w.spec.name}-{i}.fake:{w.spec.http_port}" for i in range(w.ready)]
        )
        return [
            EndpointAddress(replica=f"{w.spec.name}-{i}", url=u)
            for i, u in enumerate(urls[: w.ready])
        ]

    async def delete(self, ref: WorkloadRef) -> DeleteResult:
        self._guard()
        self.delete_calls += 1
        if self.workloads.pop(ref.deployment_id, None) is None:
            return DeleteResult(already_absent=True)
        return DeleteResult()

    async def gpu_inventory(self) -> GpuInventory:
        self._guard()
        used: dict[str, int] = {}
        for w in self.workloads.values():
            cls = w.spec.resources.gpu_class
            if cls:
                used[cls] = used.get(cls, 0) + w.spec.resources.gpu_count * w.spec.replicas
        base = self.inventory or tuple(
            GpuClassInventory(c.name, total=8) for c in self.profile.spec.gpu_classes
        )
        return GpuInventory(tuple(replace(c, allocated=used.get(c.name, 0)) for c in base))

    async def list_managed(self) -> list[WorkloadRef]:
        self._guard()
        return [w.ref for w in self.workloads.values()]

    async def aclose(self) -> None:
        return None


class FakeClusterFactory:
    """Hands out one shared fake per cluster name so tests can script it."""

    def __init__(self) -> None:
        self.adapters: dict[str, FakeClusterAdapter] = {}

    def for_cluster(self, profile: ClusterProfile) -> FakeClusterAdapter:
        return self.adapters.setdefault(profile.name, FakeClusterAdapter(profile))

    def __getitem__(self, name: str) -> FakeClusterAdapter:
        return self.adapters[name]


__all__ = ["FakeClusterAdapter", "FakeClusterFactory", "FakeWorkload", "Reason"]
