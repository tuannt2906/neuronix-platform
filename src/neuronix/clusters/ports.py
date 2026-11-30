"""The ClusterAdapter port (docs/deployment/cluster-adapter.md)."""

from typing import Protocol

from neuronix.clusters.domain import (
    ApplyResult,
    ClusterHealth,
    DeleteResult,
    EndpointAddress,
    GpuInventory,
    WorkloadObservation,
    WorkloadRef,
)
from neuronix.clusters.profile import ClusterProfile
from neuronix.runtimes.domain import WorkloadSpec


class ClusterAdapter(Protocol):
    """Where and how to run a ``WorkloadSpec``. Normative behaviour (contract tests):

    * ``apply`` and ``delete`` are idempotent;
    * ``observe`` never raises for "not found" (``exists=False``), only ``ClusterUnavailable``;
    * every object carries ``managed-by=neuronix``, the deployment id and the spec generation;
    * adapters never read the platform database.
    """

    kind: str
    profile: ClusterProfile

    async def check_connectivity(self) -> ClusterHealth: ...

    async def apply(self, spec: WorkloadSpec, ref: WorkloadRef) -> ApplyResult: ...

    async def observe(self, ref: WorkloadRef) -> WorkloadObservation: ...

    async def endpoints(self, ref: WorkloadRef) -> list[EndpointAddress]:
        """Addresses of replicas whose readiness probe passes."""
        ...

    async def delete(self, ref: WorkloadRef) -> DeleteResult: ...

    async def gpu_inventory(self) -> GpuInventory: ...

    async def list_managed(self) -> list[WorkloadRef]: ...

    async def aclose(self) -> None: ...


class ClusterAdapterFactory(Protocol):
    def for_cluster(self, profile: ClusterProfile) -> ClusterAdapter: ...
