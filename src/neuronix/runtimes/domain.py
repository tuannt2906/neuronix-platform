"""Engine-agnostic workload description (ADR-0008).

A ``RuntimeAdapter`` turns a deployment request into a ``WorkloadSpec``; a ``ClusterAdapter`` turns
a ``WorkloadSpec`` plus a cluster profile into concrete objects. Neither knows about the other.
"""

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel


@dataclass(frozen=True, slots=True)
class ImageRef:
    repository: str
    tag: str

    def render(self, registry: str | None = None) -> str:
        """``registry/repository:tag``; a cluster's mirror replaces the registry host if set."""
        repo = self.repository
        if registry:
            first, _, rest = repo.partition("/")
            if rest and ("." in first or ":" in first or first == "localhost"):
                repo = rest  # drop the original registry host: the mirror replaces it
            repo = f"{registry.rstrip('/')}/{repo}"
        return f"{repo}:{self.tag}"


@dataclass(frozen=True, slots=True)
class PortSpec:
    name: str
    container_port: int


@dataclass(frozen=True, slots=True)
class ProbeSpec:
    path: str
    port: str
    initial_delay_seconds: int = 0
    period_seconds: int = 10
    timeout_seconds: int = 5
    failure_threshold: int = 3


@dataclass(frozen=True, slots=True)
class ProbeSet:
    startup: ProbeSpec
    readiness: ProbeSpec
    liveness: ProbeSpec


@dataclass(frozen=True, slots=True)
class ResourceSpec:
    gpu_class: str | None = None  # a logical class from the cluster profile
    gpu_count: int = 0
    cpu: str | None = None
    memory: str | None = None
    shm_size: str | None = None


@dataclass(frozen=True, slots=True)
class ModelSource:
    version_id: str
    artifact_uri: str  # s3://bucket/prefix/
    mount_path: str  # where the engine finds the weights
    digest: str | None = None


@dataclass(frozen=True, slots=True)
class ModelInfo:
    version_id: str
    task: str
    artifact_uri: str | None
    digest: str | None = None
    context_length: int | None = None
    required_gpu_memory_gib: float | None = None
    supported_engines: tuple[str, ...] = ()
    adapter_type: str | None = None


@dataclass(frozen=True, slots=True)
class WorkloadRequest:
    deployment_id: str
    slug: str
    generation: int
    served_name: str
    replicas: int
    resources: ResourceSpec
    params: BaseModel
    model: ModelInfo
    image: ImageRef
    command: tuple[str, ...] = ()
    loading_timeout_seconds: int = 1800


@dataclass(frozen=True, slots=True)
class WorkloadSpec:
    name: str
    deployment_id: str
    generation: int
    engine: str
    served_model_name: str
    image: ImageRef
    command: tuple[str, ...]
    args: tuple[str, ...]
    env: tuple[tuple[str, str], ...]
    ports: tuple[PortSpec, ...]
    resources: ResourceSpec
    model_source: ModelSource | None
    probes: ProbeSet
    replicas: int
    termination_grace_seconds: int = 60
    labels: dict[str, str] = field(default_factory=dict)

    @property
    def http_port(self) -> int:
        return next(p.container_port for p in self.ports if p.name == "http")


@dataclass(frozen=True, slots=True)
class RuntimeCapabilities:
    tasks: frozenset[str]
    streaming: bool = True
    lora: bool = False
    tensor_parallel: bool = False
    usage_in_stream: bool = True
    openai_compatible: bool = True


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    field: str
    message: str


@dataclass(frozen=True, slots=True)
class ServingCheck:
    ok: bool
    detail: str = ""


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int
    json: Any = None
