"""In-memory repositories for the serving half (deployments, clusters, aliases, usage)."""

from dataclasses import replace
from datetime import datetime
from typing import Any

from neuronix.deployment.domain import (
    ClusterRecord,
    Deployment,
    DeploymentEvent,
    DeploymentState,
    EndpointRecord,
)
from neuronix.router.aliases import Alias


class Deployments:
    def __init__(self, db: Any) -> None:
        self.db = db

    async def add(self, deployment: Deployment) -> None:
        self.db.deployments[deployment.id] = deployment

    async def get(self, deployment_id: str) -> Deployment | None:
        return self.db.deployments.get(deployment_id)

    async def get_live_by_slug(self, project_id: str, slug: str) -> Deployment | None:
        return next(
            (
                d
                for d in self.db.deployments.values()
                if d.project_id == project_id
                and d.slug == slug
                and d.state is not DeploymentState.TERMINATED
            ),
            None,
        )

    async def get_by_idempotency_key(self, project_id: str, key: str) -> Deployment | None:
        return next(
            (
                d
                for d in self.db.deployments.values()
                if d.project_id == project_id and d.idempotency_key == key
            ),
            None,
        )

    async def search(
        self,
        *,
        project_id: str | None,
        state: str | None,
        cluster_id: str | None,
        model_version_id: str | None,
        limit: int,
        after_id: str | None,
    ) -> list[Deployment]:
        rows = sorted(self.db.deployments.values(), key=lambda d: d.id)
        rows = [
            d
            for d in rows
            if (project_id is None or d.project_id == project_id)
            and (state is None or d.state.value == state)
            and (cluster_id is None or d.cluster_id == cluster_id)
            and (model_version_id is None or d.model_version_id == model_version_id)
            and (after_id is None or d.id > after_id)
        ]
        return rows[:limit]

    async def list_unfinished(self) -> list[Deployment]:
        return [
            d for d in self.db.deployments.values() if d.state is not DeploymentState.TERMINATED
        ]

    async def count_live_on_cluster(self, cluster_id: str) -> int:
        return sum(
            1
            for d in self.db.deployments.values()
            if d.cluster_id == cluster_id and d.state is not DeploymentState.TERMINATED
        )

    async def update(self, deployment: Deployment) -> None:
        self.db.deployments[deployment.id] = deployment

    async def add_event(self, event: DeploymentEvent) -> None:
        self.db.events.append(replace(event, id=len(self.db.events) + 1))

    async def list_events(self, deployment_id: str, limit: int) -> list[DeploymentEvent]:
        return [e for e in reversed(self.db.events) if e.deployment_id == deployment_id][:limit]

    async def list_endpoints(self, deployment_id: str) -> list[EndpointRecord]:
        return sorted(self.db.endpoints.get(deployment_id, {}).values(), key=lambda e: e.replica)

    async def replace_endpoints(
        self, deployment_id: str, endpoints: list[EndpointRecord], now: datetime
    ) -> bool:
        old = self.db.endpoints.get(deployment_id, {})
        new = {e.replica: e for e in endpoints}

        def shape(m: dict[str, EndpointRecord]) -> dict[str, tuple[str, bool]]:
            return {k: (e.url, e.ready) for k, e in m.items()}

        self.db.endpoints[deployment_id] = new
        return shape(old) != shape(new)


class Clusters:
    def __init__(self, db: Any) -> None:
        self.db = db

    async def upsert(self, cluster: ClusterRecord, now: datetime) -> None:
        old = self.db.clusters.get(cluster.id)
        self.db.clusters[cluster.id] = replace(
            cluster,
            status=old.status if old else "unknown",
            gpu_inventory=old.gpu_inventory if old else None,
        )

    async def get(self, cluster_id: str) -> ClusterRecord | None:
        return self.db.clusters.get(cluster_id)

    async def list_all(self) -> list[ClusterRecord]:
        return sorted(self.db.clusters.values(), key=lambda c: c.id)

    async def set_status(
        self,
        cluster_id: str,
        status: str,
        detail: str | None,
        inventory: dict[str, Any] | None,
        now: datetime,
    ) -> None:
        self.db.clusters[cluster_id] = replace(
            self.db.clusters[cluster_id],
            status=status,
            status_detail=detail,
            gpu_inventory=inventory,
            last_seen_at=now if status == "ready" else None,
        )


class Aliases:
    def __init__(self, db: Any) -> None:
        self.db = db

    async def add(self, alias: Alias) -> None:
        self.db.aliases[alias.id] = alias

    async def get(self, alias_id: str) -> Alias | None:
        return self.db.aliases.get(alias_id)

    async def get_by_name(self, project_id: str, name: str) -> Alias | None:
        return next(
            (a for a in self.db.aliases.values() if a.project_id == project_id and a.name == name),
            None,
        )

    async def list_for_project(self, project_id: str | None) -> list[Alias]:
        return [
            a for a in self.db.aliases.values() if project_id is None or a.project_id == project_id
        ]

    async def replace(self, alias: Alias) -> None:
        self.db.aliases[alias.id] = alias

    async def delete(self, alias_id: str) -> None:
        self.db.aliases.pop(alias_id, None)

    async def deployment_project(self, deployment_id: str) -> str | None:
        dep = self.db.deployments.get(deployment_id)
        return dep.project_id if dep else None


class Usage:
    def __init__(self, db: Any) -> None:
        self.db = db

    async def add_many(self, rows: list[dict[str, Any]]) -> None:
        self.db.usage.extend(rows)

    async def summary(
        self, project_id: str | None, since: datetime, until: datetime, group_by: str
    ) -> list[dict[str, Any]]:
        column = {"model": "model_name", "key": "api_key_id", "day": "ts"}[group_by]
        groups: dict[Any, dict[str, Any]] = {}
        for r in self.db.usage:
            if (project_id and r["project_id"] != project_id) or not since <= r["ts"] < until:
                continue
            g = groups.setdefault(
                r[column],
                {
                    "group": r[column],
                    "requests": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "errors": 0,
                },
            )
            g["requests"] += 1
            g["prompt_tokens"] += r["prompt_tokens"]
            g["completion_tokens"] += r["completion_tokens"]
            g["errors"] += r["status_code"] >= 500
        return list(groups.values())
