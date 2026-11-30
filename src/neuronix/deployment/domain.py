"""Pure deployment domain: entities and the state machine (docs/architecture/diagrams)."""

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from neuronix.clusters.domain import Reason, WorkloadObservation
from neuronix.core.errors import InvalidRequestError

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class DeploymentState(StrEnum):
    PENDING = "PENDING"
    SCHEDULING = "SCHEDULING"
    LOADING = "LOADING"
    READY = "READY"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"
    TERMINATING = "TERMINATING"
    TERMINATED = "TERMINATED"


ACTIVE_STATES = tuple(s for s in DeploymentState if s is not DeploymentState.TERMINATED)
_CRASH = (Reason.CRASH_LOOP, Reason.OOM_KILLED)


@dataclass(frozen=True, slots=True)
class Timeouts:
    scheduling_seconds: int = 600
    loading_seconds: int = 1800
    degraded_grace_seconds: int = 120
    drain_seconds: int = 10

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Timeouts":
        known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        unknown = set(raw) - set(known)
        if unknown:
            raise InvalidRequestError(f"unknown timeout(s): {', '.join(sorted(unknown))}")
        merged = cls(**known)
        if any(v < 1 for v in asdict(merged).values()):
            raise InvalidRequestError("timeouts must be positive seconds")
        return merged

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Deployment:
    id: str
    project_id: str
    slug: str
    model_version_id: str
    cluster_id: str
    engine: str
    gpu_class: str
    gpus_per_replica: int
    replicas: int
    min_ready: int
    engine_params: dict[str, Any]
    timeouts: Timeouts
    state: DeploymentState
    state_since: datetime
    created_at: datetime
    generation: int = 1
    observed_generation: int = 0
    serving_generation: int = 0
    reason_code: str | None = None
    message: str | None = None
    idempotency_key: str | None = None
    created_by: str | None = None


@dataclass(frozen=True, slots=True)
class DeploymentEvent:
    deployment_id: str
    to_state: DeploymentState
    generation: int
    observed_at: datetime
    from_state: DeploymentState | None = None
    reason_code: str | None = None
    message: str | None = None
    id: int = 0


@dataclass(frozen=True, slots=True)
class EndpointRecord:
    id: str
    deployment_id: str
    replica: str
    url: str
    exposure: str
    served_model_name: str
    ready: bool = True
    last_check_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ClusterRecord:
    id: str
    adapter_kind: str
    environment: str
    profile_snapshot: dict[str, Any]
    profile_hash: str
    status: str = "unknown"
    status_detail: str | None = None
    gpu_inventory: dict[str, Any] | None = None
    last_seen_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Transition:
    to: DeploymentState
    reason: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class DeploymentDetail:
    deployment: Deployment
    endpoints: list[EndpointRecord] = field(default_factory=list)
    events: list[DeploymentEvent] = field(default_factory=list)


def validate_slug(slug: str) -> str:
    if not _SLUG.match(slug):
        raise InvalidRequestError(
            "slug must be lowercase letters, digits and '-' (max 63 chars), "
            "starting with a letter or digit"
        )
    return slug


def next_state(
    *,
    state: DeploymentState,
    obs: WorkloadObservation,
    serving: int,
    min_ready: int,
    timeouts: Timeouts,
    elapsed_seconds: float,
) -> Transition | None:
    """The one place that decides what a deployment's state becomes. Pure and table-tested.

    ``serving`` is the number of replicas that are *ready and verified to serve the model*
    (readiness probe passed and the runtime adapter's serving check succeeded). A running
    container is never enough (spec 4.3).
    """
    S = DeploymentState
    if state in (S.PENDING, S.FAILED, S.TERMINATING, S.TERMINATED):
        return None  # PENDING is applied by the reconciler; FAILED waits for a new generation

    if not obs.exists and state in (S.LOADING, S.READY, S.DEGRADED):
        # Someone deleted the workload behind our back: converge by applying it again.
        return Transition(S.PENDING, "WorkloadMissing", "the workload disappeared; re-applying")

    if state is S.SCHEDULING:
        if obs.running >= 1:
            return Transition(S.LOADING)
        if failure := obs.has(*_CRASH, Reason.ARTIFACT_FETCH_ERROR):
            return Transition(S.FAILED, failure.reason.value, failure.message)
        # Downloading weights is loading work, not scheduling: it gets the (longer) loading budget.
        budget = (
            timeouts.loading_seconds
            if obs.has(Reason.FETCHING_ARTIFACT)
            else timeouts.scheduling_seconds
        )
        if elapsed_seconds > budget:
            first = obs.conditions[0] if obs.conditions else None
            return Transition(
                S.FAILED,
                first.reason.value if first else "SchedulingTimeout",
                first.message if first else "no replica started in time",
            )
        return None

    if state is S.LOADING:
        if serving >= min_ready:
            return Transition(S.READY)
        if crash := obs.has(*_CRASH):
            return Transition(S.FAILED, crash.reason.value, crash.message)
        if elapsed_seconds > timeouts.loading_seconds:
            return Transition(S.FAILED, "LoadTimeout", "the model did not become ready in time")
        return None

    if state is S.READY:
        if serving < min_ready:
            return Transition(
                S.DEGRADED,
                "ReplicasUnavailable",
                f"{serving} of {min_ready} required replicas serve",
            )
        return None

    # DEGRADED
    if serving >= min_ready:
        return Transition(S.READY)
    if serving == 0 and elapsed_seconds > timeouts.degraded_grace_seconds:
        return Transition(S.FAILED, "NoReadyReplicas", "no replica has served for too long")
    return None
