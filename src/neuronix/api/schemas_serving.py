"""Schemas of the serving half of the management API (deployments, clusters, aliases, usage)."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from neuronix.deployment.clusters import ClusterView
from neuronix.deployment.domain import Deployment, DeploymentDetail, DeploymentEvent
from neuronix.router.aliases import Alias


class DeploymentCreate(BaseModel):
    slug: str
    model_id: str
    version: str
    cluster: str
    engine: str
    gpu_class: str
    gpus_per_replica: int = Field(ge=0)
    replicas: int = Field(default=1, ge=1)
    min_ready: int = Field(default=1, ge=1)
    engine_params: dict[str, Any] = Field(default_factory=dict)
    timeouts: dict[str, int] = Field(default_factory=dict)


class DeploymentPatch(BaseModel):
    replicas: int | None = Field(default=None, ge=1)
    min_ready: int | None = Field(default=None, ge=1)
    engine_params: dict[str, Any] | None = None
    timeouts: dict[str, int] | None = None


class EventOut(BaseModel):
    id: int
    from_state: str | None
    to_state: str
    reason_code: str | None
    message: str | None
    generation: int
    observed_at: datetime

    @classmethod
    def of(cls, e: DeploymentEvent) -> "EventOut":
        return cls(
            id=e.id,
            from_state=e.from_state.value if e.from_state else None,
            to_state=e.to_state.value,
            reason_code=e.reason_code,
            message=e.message,
            generation=e.generation,
            observed_at=e.observed_at,
        )


class InferenceHint(BaseModel):
    """How to call the deployment: through the gateway, by model name."""

    model: str
    base_path: str = "/v1"


class DeploymentOut(BaseModel):
    id: str
    project_id: str
    slug: str
    model_version_id: str
    cluster: str
    engine: str
    gpu_class: str
    gpus_per_replica: int
    replicas: int
    min_ready: int
    engine_params: dict[str, Any]
    timeouts: dict[str, int]
    state: str
    reason_code: str | None
    message: str | None
    generation: int
    observed_generation: int
    serving_generation: int
    ready_replicas: int | None = None
    inference: InferenceHint
    created_at: datetime
    events: list[EventOut] | None = None

    @classmethod
    def of(cls, d: Deployment, *, detail: DeploymentDetail | None = None) -> "DeploymentOut":
        return cls(
            id=d.id,
            project_id=d.project_id,
            slug=d.slug,
            model_version_id=d.model_version_id,
            cluster=d.cluster_id,
            engine=d.engine,
            gpu_class=d.gpu_class,
            gpus_per_replica=d.gpus_per_replica,
            replicas=d.replicas,
            min_ready=d.min_ready,
            engine_params=d.engine_params,
            timeouts=d.timeouts.to_dict(),
            state=d.state.value,
            reason_code=d.reason_code,
            message=d.message,
            generation=d.generation,
            observed_generation=d.observed_generation,
            serving_generation=d.serving_generation,
            ready_replicas=len(detail.endpoints) if detail else None,
            inference=InferenceHint(model=d.slug),
            created_at=d.created_at,
            events=[EventOut.of(e) for e in detail.events] if detail else None,
        )


class ClusterOut(BaseModel):
    id: str
    adapter: str
    environment: str
    status: str
    status_detail: str | None
    exposure: str
    gpu_classes: list[dict[str, Any]]
    limits: dict[str, int]
    gpu_inventory: dict[str, Any] | None
    last_seen_at: datetime | None

    @classmethod
    def of(cls, v: ClusterView) -> "ClusterOut":
        return cls(**{f: getattr(v, f) for f in cls.model_fields})


class AliasTargetIn(BaseModel):
    deployment_id: str
    weight: int = Field(default=1, ge=0)
    priority: int = Field(default=0, ge=0)


class AliasCreate(BaseModel):
    name: str
    routing_policy: str = "round_robin"
    targets: list[AliasTargetIn] = Field(min_length=1)


class AliasPatch(BaseModel):
    routing_policy: str | None = None
    targets: list[AliasTargetIn] | None = Field(default=None, min_length=1)


class AliasOut(BaseModel):
    id: str
    project_id: str
    name: str
    routing_policy: str
    targets: list[AliasTargetIn]

    @classmethod
    def of(cls, a: Alias) -> "AliasOut":
        return cls(
            id=a.id,
            project_id=a.project_id,
            name=a.name,
            routing_policy=a.routing_policy,
            targets=[
                AliasTargetIn(deployment_id=t.deployment_id, weight=t.weight, priority=t.priority)
                for t in a.targets
            ],
        )


class EngineOut(BaseModel):
    engine: str
    tasks: list[str]
    streaming: bool
    lora: bool
    tensor_parallel: bool
    params_schema: dict[str, Any]
    configured: bool = Field(description="False until runtimes.<engine> names an image")
