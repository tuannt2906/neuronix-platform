"""SQL for routing: aliases, the endpoint snapshot, and usage records."""

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from neuronix.database.orm import (
    AliasTargetRow,
    DeploymentEndpointRow,
    DeploymentRow,
    ModelAliasRow,
    UsageRecordRow,
)
from neuronix.router.aliases import Alias, AliasTarget
from neuronix.router.domain import Endpoint, ModelRoute, RouteTarget, Snapshot

_LIVE = ("PENDING", "SCHEDULING", "LOADING", "READY", "DEGRADED", "FAILED")


class SqlAliasRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, alias: Alias) -> None:
        self._s.add(
            ModelAliasRow(
                id=alias.id,
                project_id=alias.project_id,
                name=alias.name,
                routing_policy=alias.routing_policy,
            )
        )
        await self._s.flush()
        await self._set_targets(alias)

    async def _set_targets(self, alias: Alias) -> None:
        await self._s.execute(delete(AliasTargetRow).where(AliasTargetRow.alias_id == alias.id))
        for t in alias.targets:
            self._s.add(
                AliasTargetRow(
                    alias_id=alias.id,
                    deployment_id=t.deployment_id,
                    weight=t.weight,
                    priority=t.priority,
                )
            )
        await self._s.flush()

    async def _load(self, rows: list[ModelAliasRow]) -> list[Alias]:
        if not rows:
            return []
        targets = (
            await self._s.execute(
                select(AliasTargetRow).where(AliasTargetRow.alias_id.in_([r.id for r in rows]))
            )
        ).scalars()
        grouped: dict[str, list[AliasTarget]] = defaultdict(list)
        for t in targets:
            grouped[t.alias_id].append(AliasTarget(t.deployment_id, t.weight, t.priority))
        return [
            Alias(
                r.id,
                r.project_id,
                r.name,
                r.routing_policy,
                tuple(sorted(grouped[r.id], key=lambda x: x.deployment_id)),
            )
            for r in rows
        ]

    async def get(self, alias_id: str) -> Alias | None:
        row = await self._s.get(ModelAliasRow, alias_id)
        return (await self._load([row]))[0] if row else None

    async def get_by_name(self, project_id: str, name: str) -> Alias | None:
        row = (
            await self._s.execute(
                select(ModelAliasRow).where(
                    ModelAliasRow.project_id == project_id, ModelAliasRow.name == name
                )
            )
        ).scalar()
        return (await self._load([row]))[0] if row else None

    async def list_for_project(self, project_id: str | None) -> list[Alias]:
        query = select(ModelAliasRow).order_by(ModelAliasRow.name)
        if project_id:
            query = query.where(ModelAliasRow.project_id == project_id)
        return await self._load(list((await self._s.execute(query)).scalars()))

    async def replace(self, alias: Alias) -> None:
        row = await self._s.get(ModelAliasRow, alias.id)
        assert row is not None
        row.routing_policy = alias.routing_policy
        await self._set_targets(alias)

    async def delete(self, alias_id: str) -> None:
        await self._s.execute(delete(ModelAliasRow).where(ModelAliasRow.id == alias_id))

    async def deployment_project(self, deployment_id: str) -> str | None:
        return (
            await self._s.execute(
                select(DeploymentRow.project_id).where(DeploymentRow.id == deployment_id)
            )
        ).scalar()


REMOTE_EXPOSURES = frozenset({"ingress", "gateway-api"})


def snapshot_loader(  # type: ignore[no-untyped-def]
    session_factory: async_sessionmaker[AsyncSession],
    upstream_tokens: Mapping[str, str] | None = None,
):
    """An async callable that reads the whole routing table in one short transaction.

    ``upstream_tokens`` maps a cluster id to the bearer token its ingress expects; it is attached
    only to endpoints reached through a remote exposure (ingress or Gateway API), never to pod or
    container addresses.
    """
    tokens = upstream_tokens or {}

    async def load() -> Snapshot:
        async with session_factory() as s:
            deployments = (
                await s.execute(
                    select(
                        DeploymentRow.id,
                        DeploymentRow.project_id,
                        DeploymentRow.slug,
                        DeploymentRow.cluster_id,
                    ).where(DeploymentRow.state.in_(_LIVE))
                )
            ).all()
            endpoint_rows = (
                await s.execute(
                    select(DeploymentEndpointRow).where(DeploymentEndpointRow.ready.is_(True))
                )
            ).scalars()
            cluster_of = {dep_id: cluster for dep_id, _, _, cluster in deployments}
            by_dep: dict[str, list[Endpoint]] = defaultdict(list)
            for e in endpoint_rows:
                bearer = (
                    tokens.get(cluster_of.get(e.deployment_id, ""))
                    if e.exposure in REMOTE_EXPOSURES
                    else None
                )
                by_dep[e.deployment_id].append(
                    Endpoint(e.id, e.deployment_id, e.url.rstrip("/"), e.served_model_name, bearer)
                )
            routes: dict[tuple[str, str], ModelRoute] = {}
            for dep_id, project_id, slug, _cluster in deployments:
                routes[(project_id, slug)] = ModelRoute(
                    slug,
                    "least_connections",
                    (RouteTarget(dep_id, tuple(by_dep.get(dep_id, ()))),),
                    kind="deployment",
                )
            alias_rows = list((await s.execute(select(ModelAliasRow))).scalars())
            targets = (await s.execute(select(AliasTargetRow))).scalars()
            by_alias: dict[str, list[AliasTargetRow]] = defaultdict(list)
            for t in targets:
                by_alias[t.alias_id].append(t)
            live_ids = {d[0] for d in deployments}
            for a in alias_rows:
                routes[(a.project_id, a.name)] = ModelRoute(  # an alias shadows a same-named slug
                    a.name,
                    a.routing_policy,
                    tuple(
                        RouteTarget(
                            t.deployment_id,
                            tuple(by_dep.get(t.deployment_id, ())),
                            t.weight,
                            t.priority,
                        )
                        for t in by_alias[a.id]
                        if t.deployment_id in live_ids
                    ),
                    kind="alias",
                )
            return Snapshot(routes)

    return load


class SqlUsageRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add_many(self, rows: list[dict[str, object]]) -> None:
        if rows:
            await self._s.execute(insert(UsageRecordRow), rows)

    async def summary(
        self, project_id: str | None, since: datetime, until: datetime, group_by: str
    ) -> list[dict[str, object]]:
        column = {
            "model": UsageRecordRow.model_name,
            "key": UsageRecordRow.api_key_id,
            "day": func.date_trunc("day", UsageRecordRow.ts),
        }[group_by]
        query: Any = (
            select(
                column.label("group"),
                func.count().label("requests"),
                func.coalesce(func.sum(UsageRecordRow.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(UsageRecordRow.completion_tokens), 0).label(
                    "completion_tokens"
                ),
                func.count().filter(UsageRecordRow.status_code >= 500).label("errors"),
            )
            .where(UsageRecordRow.ts >= since, UsageRecordRow.ts < until)
            .group_by(column)
            .order_by(column)
        )
        if project_id:
            query = query.where(UsageRecordRow.project_id == project_id)
        return [dict(r._mapping) for r in (await self._s.execute(query)).all()]
