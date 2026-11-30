"""Normalised description of a workload as observed on a cluster (ADR-0009).

Adapters translate their backend (containers, pods) into these types, so the deployment
controller never sees backend specifics.
"""

from dataclasses import dataclass, field
from enum import StrEnum

from neuronix.core.errors import DependencyUnavailableError


class Reason(StrEnum):
    UNSCHEDULABLE = "Unschedulable"
    IMAGE_PULL_ERROR = "ImagePullError"
    ARTIFACT_FETCH_ERROR = "ArtifactFetchError"
    FETCHING_ARTIFACT = "FetchingArtifact"
    OOM_KILLED = "OOMKilled"
    CRASH_LOOP = "CrashLoop"
    EVICTED = "Evicted"
    PROBE_FAILING = "ProbeFailing"
    INVALID_SPEC = "InvalidSpec"


class ClusterUnavailable(DependencyUnavailableError):
    """The cluster itself cannot be reached (as opposed to a workload not existing)."""

    code = "cluster_unavailable"


class ApplyError(Exception):
    """The workload could not be applied for a reason a retry will not fix."""

    def __init__(self, reason: Reason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True, slots=True)
class WorkloadRef:
    deployment_id: str
    name: str
    cluster: str


@dataclass(frozen=True, slots=True)
class EndpointAddress:
    replica: str
    url: str  # base URL of the engine's HTTP API, no trailing slash


@dataclass(frozen=True, slots=True)
class Condition:
    reason: Reason
    message: str = ""


@dataclass(frozen=True, slots=True)
class WorkloadObservation:
    exists: bool
    desired_replicas: int = 0
    scheduled: int = 0  # replicas placed on a node / container created
    running: int = 0  # main container running
    ready: int = 0  # readiness probe passing
    generation_applied: int = 0  # the oldest spec generation still present
    conditions: tuple[Condition, ...] = ()
    messages: tuple[str, ...] = ()

    def has(self, *reasons: Reason) -> Condition | None:
        return next((c for c in self.conditions if c.reason in reasons), None)


@dataclass(frozen=True, slots=True)
class ApplyResult:
    created: bool = False
    changed: bool = False
    # True while the spec is not fully applied yet (e.g. the docker adapter is still fetching model
    # weights). The controller keeps calling ``apply`` until it returns with ``pending`` False.
    pending: bool = False


@dataclass(frozen=True, slots=True)
class DeleteResult:
    already_absent: bool = False


@dataclass(frozen=True, slots=True)
class ClusterHealth:
    reachable: bool
    detail: str = ""
    version: str | None = None


@dataclass(frozen=True, slots=True)
class GpuClassInventory:
    name: str
    total: int | None  # None when the backend cannot tell (a single Docker host)
    allocated: int = 0
    nodes: int | None = None


@dataclass(frozen=True, slots=True)
class GpuInventory:
    classes: tuple[GpuClassInventory, ...] = field(default_factory=tuple)
