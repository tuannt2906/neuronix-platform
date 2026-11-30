"""Ports of the deployment module. SQL implementations live in ``database.repositories``."""

from datetime import datetime
from types import TracebackType
from typing import Any, Protocol, Self

from neuronix.deployment.domain import (
    ClusterRecord,
    Deployment,
    DeploymentEvent,
    EndpointRecord,
)
from neuronix.models.ports import ModelRepository, VersionRepository
from neuronix.security.ports import AuditRepository, ProjectRepository


class DeploymentRepository(Protocol):
    async def add(self, deployment: Deployment) -> None: ...
    async def get(self, deployment_id: str) -> Deployment | None: ...
    async def get_live_by_slug(self, project_id: str, slug: str) -> Deployment | None: ...
    async def get_by_idempotency_key(self, project_id: str, key: str) -> Deployment | None: ...
    async def search(
        self,
        *,
        project_id: str | None,
        state: str | None,
        cluster_id: str | None,
        model_version_id: str | None,
        limit: int,
        after_id: str | None,
    ) -> list[Deployment]: ...
    async def list_unfinished(self) -> list[Deployment]:
        """Every deployment the reconciler still has to look after (not TERMINATED)."""
        ...

    async def count_live_on_cluster(self, cluster_id: str) -> int: ...
    async def update(self, deployment: Deployment) -> None: ...
    async def add_event(self, event: DeploymentEvent) -> None: ...
    async def list_events(self, deployment_id: str, limit: int) -> list[DeploymentEvent]: ...
    async def list_endpoints(self, deployment_id: str) -> list[EndpointRecord]: ...
    async def replace_endpoints(
        self, deployment_id: str, endpoints: list[EndpointRecord], now: datetime
    ) -> bool:
        """Make the stored endpoint set equal to ``endpoints``. True if anything changed."""
        ...


class ClusterRepository(Protocol):
    async def upsert(self, cluster: ClusterRecord, now: datetime) -> None: ...
    async def get(self, cluster_id: str) -> ClusterRecord | None: ...
    async def list_all(self) -> list[ClusterRecord]: ...
    async def set_status(
        self,
        cluster_id: str,
        status: str,
        detail: str | None,
        inventory: dict[str, Any] | None,
        now: datetime,
    ) -> None: ...


class DeploymentUnitOfWork(Protocol):
    @property
    def deployments(self) -> DeploymentRepository: ...
    @property
    def clusters(self) -> ClusterRepository: ...
    @property
    def models(self) -> ModelRepository: ...
    @property
    def versions(self) -> VersionRepository: ...
    @property
    def projects(self) -> ProjectRepository: ...
    @property
    def audit(self) -> AuditRepository: ...

    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class EndpointPublisher(Protocol):
    """Tells gateways that a deployment's endpoint set changed (best effort; they also poll)."""

    async def publish(self, deployment_ids: list[str]) -> None: ...
