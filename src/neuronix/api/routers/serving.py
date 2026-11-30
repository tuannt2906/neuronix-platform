"""``/api/v1``: deployments, clusters, GPU resources, engines, aliases, usage and metrics."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Response, status

from neuronix.api.deps import CurrentPrincipal, Services
from neuronix.api.schemas_serving import (
    AliasCreate,
    AliasOut,
    AliasPatch,
    AliasTargetIn,
    ClusterOut,
    DeploymentCreate,
    DeploymentOut,
    DeploymentPatch,
    EngineOut,
    EventOut,
)
from neuronix.core.pagination import Page
from neuronix.deployment.service import CreateDeployment, UpdateDeployment
from neuronix.router.aliases import AliasTarget
from neuronix.security.domain import Action

router = APIRouter(prefix="/api/v1", tags=["serving"])


@router.post("/deployments", status_code=status.HTTP_202_ACCEPTED, response_model=DeploymentOut)
async def create_deployment(
    body: DeploymentCreate,
    services: Services,
    actor: CurrentPrincipal,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> DeploymentOut:
    deployment = await services.deployments.create(
        actor,
        CreateDeployment(
            slug=body.slug,
            model_id=body.model_id,
            version=body.version,
            cluster=body.cluster,
            engine=body.engine,
            gpu_class=body.gpu_class,
            gpus_per_replica=body.gpus_per_replica,
            replicas=body.replicas,
            min_ready=body.min_ready,
            engine_params=body.engine_params,
            timeouts=body.timeouts,
        ),
        idempotency_key,
    )
    return DeploymentOut.of(deployment)


@router.get("/deployments", response_model=Page[DeploymentOut])
async def list_deployments(
    services: Services,
    actor: CurrentPrincipal,
    state: str | None = None,
    cluster: str | None = None,
    model_version_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> Page[DeploymentOut]:
    rows, next_cursor = await services.deployments.list(
        actor,
        state=state,
        cluster=cluster,
        model_version_id=model_version_id,
        limit=limit,
        cursor=cursor,
    )
    return Page[DeploymentOut](items=[DeploymentOut.of(d) for d in rows], next_cursor=next_cursor)


@router.get("/deployments/{deployment_id}", response_model=DeploymentOut)
async def get_deployment(
    deployment_id: str, services: Services, actor: CurrentPrincipal
) -> DeploymentOut:
    detail = await services.deployments.get(actor, deployment_id)
    return DeploymentOut.of(detail.deployment, detail=detail)


@router.patch(
    "/deployments/{deployment_id}",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=DeploymentOut,
)
async def patch_deployment(
    deployment_id: str, body: DeploymentPatch, services: Services, actor: CurrentPrincipal
) -> DeploymentOut:
    updated = await services.deployments.update(
        actor,
        deployment_id,
        UpdateDeployment(
            replicas=body.replicas,
            min_ready=body.min_ready,
            engine_params=body.engine_params,
            timeouts=body.timeouts,
        ),
    )
    return DeploymentOut.of(updated)


@router.delete(
    "/deployments/{deployment_id}",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=DeploymentOut,
)
async def delete_deployment(
    deployment_id: str, services: Services, actor: CurrentPrincipal
) -> DeploymentOut:
    return DeploymentOut.of(await services.deployments.delete(actor, deployment_id))


@router.get("/deployments/{deployment_id}/events", response_model=list[EventOut])
async def deployment_events(
    deployment_id: str,
    services: Services,
    actor: CurrentPrincipal,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[EventOut]:
    return [EventOut.of(e) for e in await services.deployments.events(actor, deployment_id, limit)]


@router.get("/clusters", response_model=list[ClusterOut])
async def list_clusters(services: Services, actor: CurrentPrincipal) -> list[ClusterOut]:
    return [ClusterOut.of(v) for v in await services.clusters.list_clusters(actor)]


@router.get("/clusters/{cluster_id}", response_model=ClusterOut)
async def get_cluster(cluster_id: str, services: Services, actor: CurrentPrincipal) -> ClusterOut:
    return ClusterOut.of(await services.clusters.get(actor, cluster_id))


@router.get("/gpu/resources")
async def gpu_resources(
    services: Services, actor: CurrentPrincipal, cluster_id: str | None = None
) -> list[dict[str, Any]]:
    return await services.clusters.gpu_resources(actor, cluster_id)


@router.get("/engines", response_model=list[EngineOut])
async def engines(services: Services, actor: CurrentPrincipal) -> list[EngineOut]:
    services.authorizer.require(actor, Action.MODEL_READ, actor.project_id)
    out = []
    for adapter in services.runtimes.engines():
        caps = adapter.capabilities()
        out.append(
            EngineOut(
                engine=adapter.engine,
                tasks=sorted(caps.tasks),
                streaming=caps.streaming,
                lora=caps.lora,
                tensor_parallel=caps.tensor_parallel,
                params_schema=adapter.params_model.model_json_schema(),
                configured=adapter.engine in services.configured_engines,
            )
        )
    return out


@router.post("/aliases", status_code=status.HTTP_201_CREATED, response_model=AliasOut)
async def create_alias(body: AliasCreate, services: Services, actor: CurrentPrincipal) -> AliasOut:
    alias = await services.aliases.create(
        actor, name=body.name, routing_policy=body.routing_policy, targets=_targets(body.targets)
    )
    return AliasOut.of(alias)


@router.get("/aliases", response_model=list[AliasOut])
async def list_aliases(services: Services, actor: CurrentPrincipal) -> list[AliasOut]:
    return [AliasOut.of(a) for a in await services.aliases.list_aliases(actor)]


@router.get("/aliases/{alias_id}", response_model=AliasOut)
async def get_alias(alias_id: str, services: Services, actor: CurrentPrincipal) -> AliasOut:
    return AliasOut.of(await services.aliases.get(actor, alias_id))


@router.patch("/aliases/{alias_id}", response_model=AliasOut)
async def patch_alias(
    alias_id: str, body: AliasPatch, services: Services, actor: CurrentPrincipal
) -> AliasOut:
    alias = await services.aliases.update(
        actor,
        alias_id,
        routing_policy=body.routing_policy,
        targets=_targets(body.targets) if body.targets else None,
    )
    return AliasOut.of(alias)


@router.delete("/aliases/{alias_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_alias(alias_id: str, services: Services, actor: CurrentPrincipal) -> Response:
    await services.aliases.delete(actor, alias_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/usage")
async def usage(
    services: Services,
    actor: CurrentPrincipal,
    group_by: str = "model",
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[dict[str, Any]]:
    return await services.usage.summary(actor, group_by=group_by, since=since, until=until)


@router.get("/metrics")
async def metrics_summary(
    services: Services,
    actor: CurrentPrincipal,
    window_minutes: Annotated[int, Query(ge=1, le=1440)] = 60,
) -> list[dict[str, Any]]:
    """Per-model requests, tokens and error rate (Prometheus metrics: each process's /metrics)."""
    return await services.usage.metrics_summary(actor, window_minutes=window_minutes)


def _targets(items: list[AliasTargetIn]) -> list[AliasTarget]:
    return [AliasTarget(i.deployment_id, i.weight, i.priority) for i in items]
