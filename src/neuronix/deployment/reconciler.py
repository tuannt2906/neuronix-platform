"""The deployment controller (ADR-0007): drives actual state to the declared state.

``reconcile(id)`` is idempotent and level-triggered: it reads the desired state from Postgres,
observes the cluster, asks ``next_state`` what the state should become and records the result.
It runs on the leader worker only; every pass converges, so a lost notification or a crashed
controller costs at most one resync interval.
"""

import asyncio
import contextlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from neuronix.clusters.catalog import ClusterCatalog
from neuronix.clusters.domain import (
    ApplyError,
    ApplyResult,
    ClusterUnavailable,
    Reason,
    WorkloadRef,
)
from neuronix.clusters.ports import ClusterAdapter, ClusterAdapterFactory
from neuronix.core.clock import Clock
from neuronix.core.logging import get_logger
from neuronix.deployment.domain import (
    ClusterRecord,
    Deployment,
    DeploymentEvent,
    DeploymentState,
    EndpointRecord,
    Transition,
    next_state,
)
from neuronix.deployment.metrics import DeploymentMetrics
from neuronix.deployment.ports import DeploymentUnitOfWork, EndpointPublisher
from neuronix.runtimes.domain import ImageRef, ModelInfo, ResourceSpec, WorkloadRequest
from neuronix.runtimes.ports import ServingHttp
from neuronix.runtimes.registry import RuntimeRegistry

_log = get_logger(__name__)
_FAILED = DeploymentState.FAILED


@dataclass(frozen=True, slots=True)
class RuntimeImageConfig:
    image: ImageRef
    command: tuple[str, ...] = ()


class DeploymentReconciler:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], DeploymentUnitOfWork],
        runtimes: RuntimeRegistry,
        catalog: ClusterCatalog,
        factory: ClusterAdapterFactory,
        images: Mapping[str, RuntimeImageConfig],
        http: ServingHttp,
        publisher: EndpointPublisher,
        clock: Clock,
        concurrency: int = 8,
        metrics: DeploymentMetrics | None = None,
    ) -> None:
        self._uow = uow_factory
        self._runtimes = runtimes
        self._catalog = catalog
        self._factory = factory
        self._images = images
        self._http = http
        self._publisher = publisher
        self._clock = clock
        self._sem = asyncio.Semaphore(concurrency)
        self._metrics = metrics

    # ------------------------------------------------------------------- entry points
    async def resync_all(self) -> None:
        async with self._uow() as uow:
            pending = await uow.deployments.list_unfinished()
        if self._metrics is not None:
            counts: dict[DeploymentState, int] = {}
            for d in pending:
                counts[d.state] = counts.get(d.state, 0) + 1
            self._metrics.observe_states(counts)
        await asyncio.gather(*(self._guarded(d.id) for d in pending))

    async def _guarded(self, deployment_id: str) -> None:
        async with self._sem:
            try:
                await self.reconcile(deployment_id)
            except Exception:
                _log.exception("reconcile_failed", deployment_id=deployment_id)

    async def run(
        self, stop: asyncio.Event, *, resync_seconds: float, cluster_sync_seconds: float
    ) -> None:
        last_cluster_sync = -cluster_sync_seconds
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            if loop.time() - last_cluster_sync >= cluster_sync_seconds:
                last_cluster_sync = loop.time()
                with contextlib.suppress(Exception):
                    await self.sync_clusters()
            await self.resync_all()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(resync_seconds):
                    await stop.wait()

    # ------------------------------------------------------------------------ cluster sync
    async def sync_clusters(self) -> None:
        """Publish declared profiles to the ``clusters`` table with live status and inventory."""
        from neuronix.clusters.profile import profile_hash

        for profile in self._catalog.all():
            now = self._clock.now()
            record = ClusterRecord(
                id=profile.name,
                adapter_kind=profile.spec.adapter,
                environment=profile.spec.environment,
                profile_snapshot=profile.snapshot(),
                profile_hash=profile_hash(profile),
            )
            async with self._uow() as uow:
                await uow.clusters.upsert(record, now)
                await uow.commit()
            status, detail, inventory = "unreachable", None, None
            try:
                adapter = self._factory.for_cluster(profile)
                health = await adapter.check_connectivity()
                status, detail = ("ready" if health.reachable else "unreachable"), health.detail
                if health.reachable:
                    inv = await adapter.gpu_inventory()
                    inventory = {
                        "classes": [
                            {
                                "name": c.name,
                                "total": c.total,
                                "allocated": c.allocated,
                                "nodes": c.nodes,
                            }
                            for c in inv.classes
                        ]
                    }
            except ClusterUnavailable as exc:
                detail = exc.message
            if self._metrics is not None:
                self._metrics.observe_cluster(profile.name, status == "ready")
            async with self._uow() as uow:
                await uow.clusters.set_status(
                    profile.name, status, detail, inventory, self._clock.now()
                )
                await uow.commit()

    # --------------------------------------------------------------------------- reconcile
    async def reconcile(self, deployment_id: str) -> None:
        async with self._uow() as uow:
            dep = await uow.deployments.get(deployment_id)
        if dep is None or dep.state is DeploymentState.TERMINATED:
            return
        profile = self._catalog.find(dep.cluster_id)
        if profile is None:
            if dep.state is not DeploymentState.TERMINATING:
                await self._persist(
                    dep,
                    Transition(
                        _FAILED,
                        "ClusterNotConfigured",
                        f"cluster {dep.cluster_id!r} has no profile",
                    ),
                    [],
                )
            return
        adapter = self._factory.for_cluster(profile)
        ref = WorkloadRef(dep.id, dep.slug, profile.name)
        exposure = "docker" if profile.spec.adapter == "docker" else profile.spec.exposure.mode
        try:
            if dep.state is DeploymentState.TERMINATING:
                await self._terminate(dep, adapter, ref)
            else:
                await self._converge(dep, adapter, ref, exposure)
        except ClusterUnavailable as exc:
            # An unreachable cluster says nothing about the workload: keep the state, retry later.
            _log.warning(
                "cluster_unavailable", cluster=profile.name, deployment_id=dep.id, error=exc.message
            )

    async def _converge(
        self, dep: Deployment, adapter: ClusterAdapter, ref: WorkloadRef, exposure: str
    ) -> None:
        # Apply only when the declared spec is newer than what the cluster was given: re-applying
        # every pass would rewrite the workload on each resync (the apply itself is idempotent).
        if dep.state is DeploymentState.PENDING or dep.observed_generation < dep.generation:
            try:
                result = await self._apply(dep, adapter, ref)
            except ApplyError as exc:
                await self._persist(dep, Transition(_FAILED, exc.reason.value, exc.message), [])
                return
            step = (
                Transition(
                    DeploymentState.SCHEDULING, "Applied", f"generation {dep.generation} applied"
                )
                if dep.state is DeploymentState.PENDING
                else None
            )
            # A pending apply (weights still downloading) leaves observed_generation behind, so the
            # next pass applies again; only a complete apply marks the generation as applied.
            updated = await self._persist(dep, step, None, applied=not result.pending)
            if updated is None:
                return  # raced with an API change; the next pass starts from the new truth
            dep = updated

        obs = await adapter.observe(ref)
        addresses = await adapter.endpoints(ref) if obs.ready else []
        runtime = self._runtimes.get(dep.engine)
        checks = await asyncio.gather(
            *(runtime.check_serving(self._http, a.url, dep.slug) for a in addresses)
        )
        serving = [a for a, c in zip(addresses, checks, strict=True) if c.ok]
        now = self._clock.now()
        # A rollout is not finished while pods of an older template still run: those may serve
        # (and keep their endpoints), but they must not make the new generation READY.
        rolled_out = obs.generation_applied >= dep.generation
        transition = next_state(
            state=dep.state,
            obs=obs,
            serving=len(serving) if rolled_out else 0,
            min_ready=dep.min_ready,
            timeouts=dep.timeouts,
            elapsed_seconds=(now - dep.state_since).total_seconds(),
        )
        records = [
            EndpointRecord(
                id=f"ep_{dep.id}_{a.replica}",
                deployment_id=dep.id,
                replica=a.replica,
                url=a.url,
                exposure=exposure,
                served_model_name=dep.slug,
                ready=True,
                last_check_at=now,
            )
            for a in serving
        ]
        await self._persist(dep, transition, records)

    async def _apply(
        self, dep: Deployment, adapter: ClusterAdapter, ref: WorkloadRef
    ) -> ApplyResult:
        runtime = self._runtimes.get(dep.engine)
        image = self._images.get(dep.engine)
        if image is None:
            raise ApplyError(Reason.INVALID_SPEC, f"no image configured for engine {dep.engine!r}")
        async with self._uow() as uow:
            version = await uow.versions.get_by_id(dep.model_version_id)
            model = await uow.models.get(version.model_id) if version else None
        if version is None or model is None:
            raise ApplyError(Reason.INVALID_SPEC, "the model version no longer exists")
        params = runtime.params_model.model_validate(dep.engine_params)
        spec = runtime.build_workload(
            WorkloadRequest(
                deployment_id=dep.id,
                slug=dep.slug,
                generation=dep.generation,
                served_name=dep.slug,
                replicas=dep.replicas,
                resources=ResourceSpec(dep.gpu_class, dep.gpus_per_replica),
                params=params,
                model=ModelInfo(
                    version_id=version.id,
                    task=model.task.value,
                    artifact_uri=version.artifact_uri,
                    digest=version.artifact_digest,
                    context_length=version.context_length,
                    required_gpu_memory_gib=version.required_gpu_memory_gib,
                    supported_engines=version.supported_engines,
                    adapter_type=version.adapter_type,
                ),
                image=image.image,
                command=image.command,
                loading_timeout_seconds=dep.timeouts.loading_seconds,
            )
        )
        return await adapter.apply(spec, ref)

    async def _persist(
        self,
        dep: Deployment,
        transition: Transition | None,
        records: list[EndpointRecord] | None,
        *,
        applied: bool = False,
    ) -> Deployment | None:
        """Record a transition and/or the serving endpoint set. Returns the stored deployment, or
        None if it changed under us (optimistic check on state and generation)."""
        publish = False
        async with self._uow() as uow:
            current = await uow.deployments.get(dep.id)
            if (
                current is None
                or current.generation != dep.generation
                or current.state is not dep.state
            ):
                return None
            now = self._clock.now()
            updated = current
            if applied and current.observed_generation != current.generation:
                updated = replace(updated, observed_generation=current.generation)
            if transition is not None:
                updated = replace(
                    updated,
                    state=transition.to,
                    reason_code=transition.reason,
                    message=transition.message,
                    state_since=now,
                )
                if transition.to is DeploymentState.READY:
                    updated = replace(updated, serving_generation=current.generation)
                await uow.deployments.add_event(
                    DeploymentEvent(
                        dep.id,
                        transition.to,
                        current.generation,
                        now,
                        current.state,
                        transition.reason,
                        transition.message,
                    )
                )
            if updated != current:
                await uow.deployments.update(updated)
            if records is not None and await uow.deployments.replace_endpoints(
                dep.id, records, now
            ):
                publish = True
            await uow.commit()
        if publish or (transition and DeploymentState.READY in (transition.to, dep.state)):
            await self._publisher.publish([dep.id])
        return updated

    async def _terminate(self, dep: Deployment, adapter: ClusterAdapter, ref: WorkloadRef) -> None:
        now = self._clock.now()
        async with self._uow() as uow:
            if await uow.deployments.replace_endpoints(dep.id, [], now):
                await uow.commit()
                await self._publisher.publish([dep.id])  # stop routing before deleting anything
        if (now - dep.state_since).total_seconds() < dep.timeouts.drain_seconds:
            return  # let in-flight requests finish
        await adapter.delete(ref)
        obs = await adapter.observe(ref)
        if obs.exists:
            return
        async with self._uow() as uow:
            current = await uow.deployments.get(dep.id)
            if current is None or current.state is not DeploymentState.TERMINATING:
                return
            await uow.deployments.update(
                replace(
                    current,
                    state=DeploymentState.TERMINATED,
                    state_since=now,
                    reason_code="Deleted",
                )
            )
            await uow.deployments.add_event(
                DeploymentEvent(
                    dep.id,
                    DeploymentState.TERMINATED,
                    current.generation,
                    now,
                    DeploymentState.TERMINATING,
                    "Deleted",
                )
            )
            await uow.commit()
