"""Pure routing domain: endpoints, routes, snapshots and the routing policies.

Routing uses health and load only. GPU telemetry is not an input: this router makes no claim of
GPU-aware scheduling (spec 4.6).
"""

import random
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from neuronix.core.errors import DependencyUnavailableError, NotFoundError

POLICIES = ("round_robin", "least_connections", "weighted", "priority")


class ModelNotFoundError(NotFoundError):
    code = "model_not_found"
    default_message = "The model does not exist or you do not have access to it"


class ModelNotReadyError(DependencyUnavailableError):
    code = "model_not_ready"
    default_message = "The model has no ready endpoint right now"


class OverloadedError(DependencyUnavailableError):
    code = "overloaded"
    default_message = "All endpoints for this model are at capacity"


@dataclass(frozen=True, slots=True)
class Endpoint:
    id: str
    deployment_id: str
    url: str  # base URL, no trailing slash
    served_model_name: str
    # Bearer token for a remote cluster's ingress (hub-and-spoke). Held in memory only and kept
    # out of repr, so it never reaches a log line or a test failure message.
    bearer: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class RouteTarget:
    deployment_id: str
    endpoints: tuple[Endpoint, ...]  # ready endpoints only
    weight: int = 1
    priority: int = 0


@dataclass(frozen=True, slots=True)
class ModelRoute:
    name: str
    policy: str
    targets: tuple[RouteTarget, ...]
    kind: str = "deployment"  # "deployment" (a slug) or "alias"


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything the router needs, loaded from the database and swapped atomically."""

    routes: Mapping[tuple[str, str], ModelRoute] = field(default_factory=dict)

    def route(self, project_id: str, name: str) -> ModelRoute | None:
        return self.routes.get((project_id, name))

    def visible_names(self, project_id: str) -> list[str]:
        """Names that currently have at least one ready endpoint."""
        return sorted(
            name
            for (pid, name), route in self.routes.items()
            if pid == project_id and any(t.endpoints for t in route.targets)
        )


class InFlight(Protocol):
    def __call__(self, endpoint_id: str) -> int: ...


class RoundRobin:
    def __init__(self) -> None:
        self._counters: dict[str, int] = {}

    def pick(self, key: str, endpoints: list[Endpoint]) -> Endpoint:
        ordered = sorted(endpoints, key=lambda e: e.id)
        index = self._counters.get(key, 0)
        self._counters[key] = index + 1
        return ordered[index % len(ordered)]


def least_connections(endpoints: list[Endpoint], in_flight: InFlight) -> Endpoint:
    """Fewest in-flight requests *seen by this gateway replica* (approximate across replicas)."""
    return min(endpoints, key=lambda e: (in_flight(e.id), e.id))


def choose_endpoint(
    route: ModelRoute,
    healthy: Mapping[str, list[Endpoint]],
    *,
    in_flight: InFlight,
    round_robin: RoundRobin,
    rng: random.Random,
) -> Endpoint | None:
    """Pick one endpoint among ``healthy`` (deployment id -> usable endpoints), per policy.

    ``healthy`` has already been filtered by readiness and circuit breakers: health-aware
    routing is a filter applied before every policy, not a policy itself.
    """
    targets = [t for t in route.targets if healthy.get(t.deployment_id)]
    if not targets:
        return None
    policy = route.policy
    if policy == "priority":
        best = min(t.priority for t in targets)  # lowest number first; failover to the next tier
        targets = [t for t in targets if t.priority == best]
    elif policy == "weighted":
        weighted = [t for t in targets if t.weight > 0]
        if not weighted:
            return None
        targets = [rng.choices(weighted, weights=[t.weight for t in weighted])[0]]
    pool = [e for t in targets for e in healthy[t.deployment_id]]
    if policy == "round_robin":
        return round_robin.pick(route.name, pool)
    return least_connections(pool, in_flight)
