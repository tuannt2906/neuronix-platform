"""SQL implementations of the deployment module's repository ports."""

from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from neuronix.database.orm import (
    ClusterRow,
    DeploymentEndpointRow,
    DeploymentEventRow,
    DeploymentRow,
)
from neuronix.deployment.domain import (
    ACTIVE_STATES,
    ClusterRecord,
    Deployment,
    DeploymentEvent,
    DeploymentState,
    EndpointRecord,
    Timeouts,
)


def _deployment(row: DeploymentRow | None) -> Deployment | None:
    if row is None:
        return None
    return Deployment(
        id=row.id,
        project_id=row.project_id,
        slug=row.slug,
        model_version_id=row.model_version_id,
        cluster_id=row.cluster_id,
        engine=row.engine,
        gpu_class=row.gpu_class,
        gpus_per_replica=row.gpus_per_replica,
        replicas=row.replicas,
        min_ready=row.min_ready,
        engine_params=dict(row.engine_params),
        timeouts=Timeouts.from_dict(dict(row.timeouts)),
        state=DeploymentState(row.state),
        state_since=row.state_since,
        created_at=row.created_at,
        generation=row.generation,
        observed_generation=row.observed_generation,
        serving_generation=row.serving_generation,
        reason_code=row.reason_code,
        message=row.message,
        idempotency_key=row.idempotency_key,
        created_by=row.created_by,
    )


def _values(d: Deployment) -> dict[str, object]:
    return {
        "slug": d.slug,
        "model_version_id": d.model_version_id,
        "cluster_id": d.cluster_id,
        "engine": d.engine,
        "gpu_class": d.gpu_class,
        "gpus_per_replica": d.gpus_per_replica,
        "replicas": d.replicas,
        "min_ready": d.min_ready,
        "engine_params": d.engine_params,
        "timeouts": d.timeouts.to_dict(),
        "state": d.state.value,
        "state_since": d.state_since,
        "reason_code": d.reason_code,
        "message": d.message,
        "generation": d.generation,
        "observed_generation": d.observed_generation,
        "serving_generation": d.serving_generation,
    }


class SqlDeploymentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, d: Deployment) -> None:
        self._s.add(
            DeploymentRow(
                id=d.id,
                project_id=d.project_id,
                idempotency_key=d.idempotency_key,
                created_by=d.created_by,
                created_at=d.created_at,
                **_values(d),
            )
        )
        await self._s.flush()

    async def get(self, deployment_id: str) -> Deployment | None:
        return _deployment(await self._s.get(DeploymentRow, deployment_id))

    async def get_live_by_slug(self, project_id: str, slug: str) -> Deployment | None:
        row = (
            await self._s.execute(
                select(DeploymentRow).where(
                    DeploymentRow.project_id == project_id,
                    DeploymentRow.slug == slug,
                    DeploymentRow.state != DeploymentState.TERMINATED.value,
                )
            )
        ).scalar()
        return _deployment(row)

    async def get_by_idempotency_key(self, project_id: str, key: str) -> Deployment | None:
        row = (
            await self._s.execute(
                select(DeploymentRow).where(
                    DeploymentRow.project_id == project_id, DeploymentRow.idempotency_key == key
                )
            )
        ).scalar()
        return _deployment(row)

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
        query = select(DeploymentRow).order_by(DeploymentRow.id).limit(limit)
        if project_id:
            query = query.where(DeploymentRow.project_id == project_id)
        if state:
            query = query.where(DeploymentRow.state == state)
        if cluster_id:
            query = query.where(DeploymentRow.cluster_id == cluster_id)
        if model_version_id:
            query = query.where(DeploymentRow.model_version_id == model_version_id)
        if after_id:
            query = query.where(DeploymentRow.id > after_id)
        rows = (await self._s.execute(query)).scalars()
        return [d for r in rows if (d := _deployment(r)) is not None]

    async def list_unfinished(self) -> list[Deployment]:
        rows = (
            await self._s.execute(
                select(DeploymentRow)
                .where(DeploymentRow.state.in_([s.value for s in ACTIVE_STATES]))
                .order_by(DeploymentRow.id)
            )
        ).scalars()
        return [d for r in rows if (d := _deployment(r)) is not None]

    async def count_live_on_cluster(self, cluster_id: str) -> int:
        return int(
            (
                await self._s.execute(
                    select(func.count())
                    .select_from(DeploymentRow)
                    .where(
                        DeploymentRow.cluster_id == cluster_id,
                        DeploymentRow.state != DeploymentState.TERMINATED.value,
                    )
                )
            ).scalar_one()
        )

    async def update(self, d: Deployment) -> None:
        await self._s.execute(
            update(DeploymentRow).where(DeploymentRow.id == d.id).values(**_values(d))
        )

    async def add_event(self, event: DeploymentEvent) -> None:
        self._s.add(
            DeploymentEventRow(
                deployment_id=event.deployment_id,
                from_state=event.from_state.value if event.from_state else None,
                to_state=event.to_state.value,
                reason_code=event.reason_code,
                message=event.message,
                generation=event.generation,
                observed_at=event.observed_at,
            )
        )
        await self._s.flush()

    async def list_events(self, deployment_id: str, limit: int) -> list[DeploymentEvent]:
        rows = (
            await self._s.execute(
                select(DeploymentEventRow)
                .where(DeploymentEventRow.deployment_id == deployment_id)
                .order_by(DeploymentEventRow.id.desc())
                .limit(limit)
            )
        ).scalars()
        return [
            DeploymentEvent(
                id=r.id,
                deployment_id=r.deployment_id,
                to_state=DeploymentState(r.to_state),
                generation=r.generation,
                observed_at=r.observed_at,
                from_state=DeploymentState(r.from_state) if r.from_state else None,
                reason_code=r.reason_code,
                message=r.message,
            )
            for r in rows
        ]

    async def list_endpoints(self, deployment_id: str) -> list[EndpointRecord]:
        rows = (
            await self._s.execute(
                select(DeploymentEndpointRow)
                .where(DeploymentEndpointRow.deployment_id == deployment_id)
                .order_by(DeploymentEndpointRow.replica)
            )
        ).scalars()
        return [
            EndpointRecord(
                id=r.id,
                deployment_id=r.deployment_id,
                replica=r.replica,
                url=r.url,
                exposure=r.exposure,
                served_model_name=r.served_model_name,
                ready=r.ready,
                last_check_at=r.last_check_at,
            )
            for r in rows
        ]

    async def replace_endpoints(
        self, deployment_id: str, endpoints: list[EndpointRecord], now: datetime
    ) -> bool:
        existing = {e.replica: e for e in await self.list_endpoints(deployment_id)}
        wanted = {e.replica: e for e in endpoints}
        changed = False
        for replica in existing.keys() - wanted.keys():
            await self._s.execute(
                delete(DeploymentEndpointRow).where(
                    DeploymentEndpointRow.deployment_id == deployment_id,
                    DeploymentEndpointRow.replica == replica,
                )
            )
            changed = True
        for replica, e in wanted.items():
            old = existing.get(replica)
            if old is None:
                self._s.add(
                    DeploymentEndpointRow(
                        id=e.id,
                        deployment_id=deployment_id,
                        replica=replica,
                        url=e.url,
                        exposure=e.exposure,
                        served_model_name=e.served_model_name,
                        ready=e.ready,
                        last_check_at=now,
                    )
                )
                changed = True
            elif (old.url, old.exposure, old.served_model_name, old.ready) != (
                e.url,
                e.exposure,
                e.served_model_name,
                e.ready,
            ):
                await self._s.execute(
                    update(DeploymentEndpointRow)
                    .where(DeploymentEndpointRow.id == old.id)
                    .values(
                        url=e.url,
                        exposure=e.exposure,
                        served_model_name=e.served_model_name,
                        ready=e.ready,
                        last_check_at=now,
                    )
                )
                changed = True
        await self._s.flush()
        return changed


class SqlClusterRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def upsert(self, c: ClusterRecord, now: datetime) -> None:
        # ON CONFLICT: the API (first deployment) and the worker (periodic sync) may race.
        values = {
            "adapter_kind": c.adapter_kind,
            "environment": c.environment,
            "profile_snapshot": c.profile_snapshot,
            "profile_hash": c.profile_hash,
        }
        await self._s.execute(
            pg_insert(ClusterRow)
            .values(id=c.id, **values)
            .on_conflict_do_update(index_elements=[ClusterRow.id], set_=values)
        )

    async def get(self, cluster_id: str) -> ClusterRecord | None:
        row = await self._s.get(ClusterRow, cluster_id)
        return _cluster(row) if row else None

    async def list_all(self) -> list[ClusterRecord]:
        rows = (await self._s.execute(select(ClusterRow).order_by(ClusterRow.id))).scalars()
        return [_cluster(r) for r in rows]

    async def set_status(
        self,
        cluster_id: str,
        status: str,
        detail: str | None,
        inventory: dict[str, Any] | None,
        now: datetime,
    ) -> None:
        await self._s.execute(
            update(ClusterRow)
            .where(ClusterRow.id == cluster_id)
            .values(
                status=status,
                status_detail=detail,
                gpu_inventory=inventory,
                last_seen_at=now if status == "ready" else ClusterRow.last_seen_at,
            )
        )


def _cluster(r: ClusterRow) -> ClusterRecord:
    return ClusterRecord(
        id=r.id,
        adapter_kind=r.adapter_kind,
        environment=r.environment,
        profile_snapshot=dict(r.profile_snapshot),
        profile_hash=r.profile_hash,
        status=r.status,
        status_detail=r.status_detail,
        gpu_inventory=dict(r.gpu_inventory) if r.gpu_inventory else None,
        last_seen_at=r.last_seen_at,
    )
