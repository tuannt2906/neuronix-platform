"""Deployment use cases for the management API: create, update, delete, read."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from pydantic import ValidationError

from neuronix.clusters.catalog import ClusterCatalog
from neuronix.clusters.profile import profile_hash
from neuronix.core.clock import Clock
from neuronix.core.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    UnprocessableError,
)
from neuronix.core.ids import new_id
from neuronix.core.pagination import decode_cursor, encode_cursor
from neuronix.deployment.domain import (
    ClusterRecord,
    Deployment,
    DeploymentDetail,
    DeploymentEvent,
    DeploymentState,
    Timeouts,
    validate_slug,
)
from neuronix.deployment.ports import DeploymentUnitOfWork
from neuronix.gpu.domain import fit
from neuronix.models.domain import ApprovalStatus, VersionStatus
from neuronix.runtimes.domain import ModelInfo, ResourceSpec
from neuronix.runtimes.registry import RuntimeRegistry
from neuronix.security.domain import Action, Principal
from neuronix.security.service import AccessDenied, Authorizer, write_audit


@dataclass(frozen=True, slots=True)
class CreateDeployment:
    slug: str
    model_id: str
    version: str
    cluster: str
    engine: str
    gpu_class: str
    gpus_per_replica: int
    replicas: int = 1
    min_ready: int = 1
    engine_params: Mapping[str, Any] | None = None
    timeouts: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class UpdateDeployment:
    replicas: int | None = None
    min_ready: int | None = None
    engine_params: Mapping[str, Any] | None = None
    timeouts: Mapping[str, Any] | None = None


class DeploymentService:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], DeploymentUnitOfWork],
        runtimes: RuntimeRegistry,
        catalog: ClusterCatalog,
        configured_engines: frozenset[str],
        clock: Clock,
        authorizer: Authorizer | None = None,
        approval_environments: frozenset[str] = frozenset(),
    ) -> None:
        self._uow = uow_factory
        self._runtimes = runtimes
        self._catalog = catalog
        self._configured = configured_engines
        self._clock = clock
        self._authz = authorizer or Authorizer()
        self._approval_environments = approval_environments

    # ------------------------------------------------------------------ create
    async def create(
        self, actor: Principal, cmd: CreateDeployment, idempotency_key: str | None = None
    ) -> Deployment:
        validate_slug(cmd.slug)
        if cmd.replicas < 1 or cmd.min_ready < 1 or cmd.min_ready > cmd.replicas:
            raise InvalidRequestError("replicas >= 1 and 1 <= min_ready <= replicas are required")
        if cmd.gpus_per_replica < 0:
            raise InvalidRequestError("gpus_per_replica must not be negative")
        timeouts = Timeouts.from_dict(dict(cmd.timeouts or {}))
        adapter = self._runtimes.get(cmd.engine)
        if cmd.engine not in self._configured:
            raise UnprocessableError(
                f"no container image is configured for engine {cmd.engine!r} "
                f"(set runtimes.{cmd.engine}.repository and .tag)",
                code="engine_not_configured",
            )
        profile = self._catalog.get(cmd.cluster)

        async with self._uow() as uow:
            model = await uow.models.get(cmd.model_id)
            if model is None or model.archived_at is not None:
                raise NotFoundError("model not found")
            self._authz.require(actor, Action.DEPLOYMENT_WRITE, model.project_id)
            version = await uow.versions.get(model.id, cmd.version)
            if version is None:
                raise NotFoundError("model version not found")
            if version.status is not VersionStatus.READY:
                raise ConflictError(f"version is {version.status.value}, not ready")

            environment = profile.spec.environment
            if environment in self._approval_environments:
                approval = await uow.versions.get_approval(version.id, environment)
                if approval is None or approval.status is not ApprovalStatus.APPROVED:
                    raise UnprocessableError(
                        f"cluster {cmd.cluster!r} is a {environment} environment: version "
                        f"{cmd.version!r} needs an approval for it "
                        "(POST /api/v1/models/{id}/versions/{version}/approvals)",
                        code="approval_required",
                    )
            if idem := idempotency_key:
                existing = await uow.deployments.get_by_idempotency_key(model.project_id, idem)
                if existing is not None:
                    same = (
                        existing.slug,
                        existing.model_version_id,
                        existing.cluster_id,
                        existing.engine,
                    ) == (
                        cmd.slug,
                        version.id,
                        cmd.cluster,
                        cmd.engine,
                    )
                    if not same:
                        raise ConflictError(
                            "this Idempotency-Key was used for a different request",
                            code="idempotency_mismatch",
                        )
                    return existing
            if await uow.deployments.get_live_by_slug(model.project_id, cmd.slug) is not None:
                raise ConflictError(f"a deployment named {cmd.slug!r} already exists")

            caps = adapter.capabilities()
            if version.supported_engines and cmd.engine not in version.supported_engines:
                raise UnprocessableError(
                    f"version supports {', '.join(version.supported_engines)}, not {cmd.engine}"
                )
            if model.task.value not in caps.tasks:
                raise UnprocessableError(
                    f"engine {cmd.engine} cannot serve {model.task.value} models"
                )

            params = self._validate_params(actor, adapter.params_model, cmd.engine_params, adapter)
            gpu_class = profile.gpu_class(cmd.gpu_class)
            if gpu_class is None:
                known = ", ".join(c.name for c in profile.spec.gpu_classes) or "none"
                raise UnprocessableError(
                    f"cluster {cmd.cluster!r} has no GPU class {cmd.gpu_class!r} "
                    f"(available: {known})",
                    code="no_fit",
                )
            verdict = fit(
                required_gib=version.required_gpu_memory_gib,
                class_memory_gib=gpu_class.memory_gib,
                gpus_per_replica=cmd.gpus_per_replica,
                max_gpus_per_replica=gpu_class.max_gpus_per_replica,
            )
            if not verdict.ok:
                raise UnprocessableError(verdict.reason, code="no_fit")
            limits = profile.spec.limits
            if cmd.replicas > limits.max_replicas_per_deployment:
                raise UnprocessableError(
                    f"cluster {cmd.cluster!r} allows at most "
                    f"{limits.max_replicas_per_deployment} replicas",
                    code="no_fit",
                )
            if (
                await uow.deployments.count_live_on_cluster(cmd.cluster)
                >= limits.max_concurrent_deployments
            ):
                raise UnprocessableError(
                    f"cluster {cmd.cluster!r} already runs "
                    f"{limits.max_concurrent_deployments} deployments",
                    code="no_fit",
                )
            info = ModelInfo(
                version_id=version.id,
                task=model.task.value,
                artifact_uri=version.artifact_uri,
                digest=version.artifact_digest,
                context_length=version.context_length,
                required_gpu_memory_gib=version.required_gpu_memory_gib,
                supported_engines=version.supported_engines,
                adapter_type=version.adapter_type,
            )
            issues = adapter.validate(
                info, params, ResourceSpec(cmd.gpu_class, cmd.gpus_per_replica)
            )
            if issues:
                raise UnprocessableError(
                    "the engine rejected the deployment",
                    code="engine_params_invalid",
                    details={"issues": [{"field": i.field, "message": i.message} for i in issues]},
                )

            now = self._clock.now()
            if await uow.clusters.get(cmd.cluster) is None:
                # deployments reference the clusters table; the worker's periodic sync may not have
                # run yet (first start), so the declared profile is recorded here as well.
                await uow.clusters.upsert(
                    ClusterRecord(
                        id=profile.name,
                        adapter_kind=profile.spec.adapter,
                        environment=profile.spec.environment,
                        profile_snapshot=profile.snapshot(),
                        profile_hash=profile_hash(profile),
                    ),
                    now,
                )
            deployment = Deployment(
                id=new_id("dep"),
                project_id=model.project_id,
                slug=cmd.slug,
                model_version_id=version.id,
                cluster_id=cmd.cluster,
                engine=cmd.engine,
                gpu_class=cmd.gpu_class,
                gpus_per_replica=cmd.gpus_per_replica,
                replicas=cmd.replicas,
                min_ready=cmd.min_ready,
                engine_params=params.model_dump(mode="json"),
                timeouts=timeouts,
                state=DeploymentState.PENDING,
                state_since=now,
                created_at=now,
                idempotency_key=idempotency_key,
                created_by=actor.id,
            )
            await uow.deployments.add(deployment)
            await uow.deployments.add_event(
                DeploymentEvent(deployment.id, DeploymentState.PENDING, 1, now, None, "Created")
            )
            await write_audit(
                uow,
                self._clock,
                actor,
                "deployment.create",
                resource_type="deployment",
                resource_id=deployment.id,
                project_id=model.project_id,
                details={
                    "slug": cmd.slug,
                    "engine": cmd.engine,
                    "cluster": cmd.cluster,
                    "version_id": version.id,
                },
            )
            await uow.commit()
        return deployment

    # ------------------------------------------------------------------ update
    async def update(
        self, actor: Principal, deployment_id: str, cmd: UpdateDeployment
    ) -> Deployment:
        async with self._uow() as uow:
            dep = await self._load(uow, actor, deployment_id, Action.DEPLOYMENT_WRITE)
            if dep.state in (DeploymentState.TERMINATING, DeploymentState.TERMINATED):
                raise ConflictError(f"deployment is {dep.state.value}")
            profile = self._catalog.get(dep.cluster_id)
            replicas = cmd.replicas if cmd.replicas is not None else dep.replicas
            min_ready = cmd.min_ready if cmd.min_ready is not None else dep.min_ready
            if replicas < 1 or min_ready < 1 or min_ready > replicas:
                raise InvalidRequestError(
                    "replicas >= 1 and 1 <= min_ready <= replicas are required"
                )
            if replicas > profile.spec.limits.max_replicas_per_deployment:
                raise UnprocessableError("replicas exceed the cluster limit", code="no_fit")
            adapter = self._runtimes.get(dep.engine)
            params = dict(dep.engine_params)
            if cmd.engine_params is not None:
                validated = self._validate_params(
                    actor, adapter.params_model, cmd.engine_params, adapter
                )
                params = validated.model_dump(mode="json")
            timeouts = (
                Timeouts.from_dict(dict(cmd.timeouts)) if cmd.timeouts is not None else dep.timeouts
            )
            changed = (replicas, min_ready, params, timeouts) != (
                dep.replicas,
                dep.min_ready,
                dep.engine_params,
                dep.timeouts,
            )
            if not changed:
                return dep
            now = self._clock.now()
            updated = replace(
                dep,
                replicas=replicas,
                min_ready=min_ready,
                engine_params=params,
                timeouts=timeouts,
                generation=dep.generation + 1,
                state=DeploymentState.PENDING,
                state_since=now,
                reason_code="SpecUpdated",
                message=None,
            )
            await uow.deployments.update(updated)
            await uow.deployments.add_event(
                DeploymentEvent(
                    dep.id,
                    DeploymentState.PENDING,
                    updated.generation,
                    now,
                    dep.state,
                    "SpecUpdated",
                )
            )
            await write_audit(
                uow,
                self._clock,
                actor,
                "deployment.update",
                resource_type="deployment",
                resource_id=dep.id,
                project_id=dep.project_id,
                details={"generation": updated.generation},
            )
            await uow.commit()
        return updated

    # ------------------------------------------------------------------ delete
    async def delete(self, actor: Principal, deployment_id: str) -> Deployment:
        async with self._uow() as uow:
            dep = await self._load(uow, actor, deployment_id, Action.DEPLOYMENT_WRITE)
            if dep.state in (DeploymentState.TERMINATING, DeploymentState.TERMINATED):
                return dep
            now = self._clock.now()
            updated = replace(
                dep, state=DeploymentState.TERMINATING, state_since=now, reason_code="Deleted"
            )
            await uow.deployments.update(updated)
            await uow.deployments.add_event(
                DeploymentEvent(
                    dep.id, DeploymentState.TERMINATING, dep.generation, now, dep.state, "Deleted"
                )
            )
            await write_audit(
                uow,
                self._clock,
                actor,
                "deployment.delete",
                resource_type="deployment",
                resource_id=dep.id,
                project_id=dep.project_id,
            )
            await uow.commit()
        return updated

    # -------------------------------------------------------------------- read
    async def get(self, actor: Principal, deployment_id: str) -> DeploymentDetail:
        async with self._uow() as uow:
            dep = await self._load(uow, actor, deployment_id, Action.DEPLOYMENT_READ)
            return DeploymentDetail(
                dep,
                await uow.deployments.list_endpoints(dep.id),
                await uow.deployments.list_events(dep.id, 20),
            )

    async def events(
        self, actor: Principal, deployment_id: str, limit: int = 100
    ) -> list[DeploymentEvent]:
        async with self._uow() as uow:
            dep = await self._load(uow, actor, deployment_id, Action.DEPLOYMENT_READ)
            return await uow.deployments.list_events(dep.id, limit)

    async def list(
        self,
        actor: Principal,
        *,
        state: str | None = None,
        cluster: str | None = None,
        model_version_id: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> tuple[list[Deployment], str | None]:
        project = None if actor.is_platform_admin else actor.project_id
        self._authz.require(actor, Action.DEPLOYMENT_READ, actor.project_id)
        after = decode_cursor(cursor).get("after") if cursor else None
        async with self._uow() as uow:
            rows = await uow.deployments.search(
                project_id=project,
                state=state,
                cluster_id=cluster,
                model_version_id=model_version_id,
                limit=limit + 1,
                after_id=after,
            )
        page = rows[:limit]
        return page, encode_cursor({"after": page[-1].id}) if len(rows) > limit and page else None

    # ----------------------------------------------------------------- helpers
    async def _load(
        self, uow: DeploymentUnitOfWork, actor: Principal, deployment_id: str, action: Action
    ) -> Deployment:
        dep = await uow.deployments.get(deployment_id)
        if dep is None:
            raise NotFoundError("deployment not found")
        self._authz.require(actor, action, dep.project_id)
        return dep

    def _validate_params(
        self, actor: Principal, model: Any, raw: Mapping[str, Any] | None, adapter: Any
    ) -> Any:
        try:
            params = model.model_validate(dict(raw or {}))
        except ValidationError as exc:
            raise UnprocessableError(
                "invalid engine_params",
                code="engine_params_invalid",
                details={
                    "errors": [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
                },
            ) from exc
        if getattr(params, "extra_args", None) and not actor.is_platform_admin:
            raise AccessDenied(
                actor.id,
                "engine_params.extra_args",
                actor.project_id,
                "only platform admins may set engine_params.extra_args",
            )
        return params
