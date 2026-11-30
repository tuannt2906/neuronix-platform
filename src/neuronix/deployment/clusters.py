"""Read-side use cases for clusters and GPU resources (profiles are read-only: ADR-0009)."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from neuronix.clusters.catalog import ClusterCatalog
from neuronix.core.errors import NotFoundError
from neuronix.deployment.domain import ClusterRecord
from neuronix.deployment.ports import DeploymentUnitOfWork
from neuronix.security.domain import Action, Principal
from neuronix.security.service import Authorizer


@dataclass(frozen=True, slots=True)
class ClusterView:
    id: str
    adapter: str
    environment: str
    status: str
    status_detail: str | None
    exposure: str
    gpu_classes: list[dict[str, Any]]
    limits: dict[str, int]
    gpu_inventory: dict[str, Any] | None
    last_seen_at: Any


class ClusterService:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], DeploymentUnitOfWork],
        catalog: ClusterCatalog,
        authorizer: Authorizer | None = None,
    ) -> None:
        self._uow = uow_factory
        self._catalog = catalog
        self._authz = authorizer or Authorizer()

    def _view(self, record: ClusterRecord | None, cluster_id: str) -> ClusterView:
        profile = self._catalog.get(cluster_id)  # NotFoundError for undeclared clusters
        spec = profile.spec
        return ClusterView(
            id=profile.name,
            adapter=spec.adapter,
            environment=spec.environment,
            status=record.status if record else "unknown",
            status_detail=record.status_detail if record else None,
            exposure=spec.exposure.mode,
            gpu_classes=[
                {
                    "name": c.name,
                    "memory_gib": c.memory_gib,
                    "max_gpus_per_replica": c.max_gpus_per_replica,
                }
                for c in spec.gpu_classes
            ],
            limits={
                "max_replicas_per_deployment": spec.limits.max_replicas_per_deployment,
                "max_concurrent_deployments": spec.limits.max_concurrent_deployments,
            },
            gpu_inventory=record.gpu_inventory if record else None,
            last_seen_at=record.last_seen_at if record else None,
        )

    async def list_clusters(self, actor: Principal) -> list[ClusterView]:
        self._authz.require(actor, Action.CLUSTER_READ, actor.project_id)
        async with self._uow() as uow:
            records = {r.id: r for r in await uow.clusters.list_all()}
        return [self._view(records.get(p.name), p.name) for p in self._catalog.all()]

    async def get(self, actor: Principal, cluster_id: str) -> ClusterView:
        self._authz.require(actor, Action.CLUSTER_READ, actor.project_id)
        async with self._uow() as uow:
            return self._view(await uow.clusters.get(cluster_id), cluster_id)

    async def gpu_resources(self, actor: Principal, cluster_id: str | None) -> list[dict[str, Any]]:
        views = (
            [await self.get(actor, cluster_id)] if cluster_id else await self.list_clusters(actor)
        )
        if cluster_id is not None and not views:
            raise NotFoundError("cluster not found")
        out = []
        for v in views:
            classes = (v.gpu_inventory or {}).get("classes", [])
            out.append(
                {"cluster": v.id, "status": v.status, "classes": classes, "utilization": None}
            )  # utilization needs the metrics source (Phase 5)
        return out
