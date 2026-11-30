"""Routing policies, circuit breaker, in-flight accounting and the cached snapshot."""

import asyncio
import random
from collections import Counter

import pytest
from hypothesis import given
from hypothesis import strategies as st

from neuronix.core.errors import NotFoundError
from neuronix.router.domain import (
    Endpoint,
    ModelNotFoundError,
    ModelNotReadyError,
    ModelRoute,
    RoundRobin,
    RouteTarget,
    Snapshot,
    choose_endpoint,
)
from neuronix.router.router import CachedEndpointRegistry, CircuitBreaker, Router

P = "prj_1"


def ep(dep: str, n: int = 0) -> Endpoint:
    return Endpoint(f"{dep}-{n}", dep, f"http://{dep}-{n}", dep)


def route(
    policy: str, *targets: RouteTarget, name: str = "m", kind: str = "deployment"
) -> ModelRoute:
    return ModelRoute(name, policy, tuple(targets), kind)


def target(dep: str, n: int = 1, *, weight: int = 1, priority: int = 0) -> RouteTarget:
    return RouteTarget(dep, tuple(ep(dep, i) for i in range(n)), weight, priority)


def make_router(*routes: ModelRoute, seed: int = 1, **breaker) -> Router:  # type: ignore[no-untyped-def]
    registry = CachedEndpointRegistry(lambda: _noop())
    registry._snapshot = Snapshot({(P, r.name): r for r in routes})
    return Router(registry, CircuitBreaker(**breaker), rng=random.Random(seed))


async def _noop() -> Snapshot:
    return Snapshot()


# ----------------------------------------------------------------------- policies
def test_round_robin_cycles_over_endpoints_in_a_stable_order() -> None:
    router = make_router(route("round_robin", target("a", 3)))
    picked = []
    for _ in range(6):
        lease = router.route(P, "m")
        picked.append(lease.endpoint.id)
        lease.release()
    assert picked == ["a-0", "a-1", "a-2", "a-0", "a-1", "a-2"]


def test_least_connections_prefers_the_idle_endpoint() -> None:
    router = make_router(route("least_connections", target("a", 2)))
    first = router.route(P, "m")
    second = router.route(P, "m")
    assert {first.endpoint.id, second.endpoint.id} == {"a-0", "a-1"}  # spread, not piled up
    first.release()
    third = router.route(P, "m")
    assert third.endpoint.id == first.endpoint.id  # the one that just freed up


def test_priority_uses_the_lowest_tier_and_fails_over_when_it_is_unhealthy() -> None:
    router = make_router(
        route("priority", target("primary", priority=0), target("backup", priority=1)),
        failure_threshold=1,
    )
    for _ in range(3):
        lease = router.route(P, "m")
        assert lease.endpoint.deployment_id == "primary"
        lease.release()
    router.report("primary-0", ok=False)  # breaker opens
    assert router.route(P, "m").endpoint.deployment_id == "backup"


def test_weighted_distribution_follows_the_weights() -> None:
    router = make_router(
        route("weighted", target("stable", weight=90), target("canary", weight=10)), seed=7
    )
    counts: Counter[str] = Counter()
    for _ in range(2000):
        lease = router.route(P, "m")
        counts[lease.endpoint.deployment_id] += 1
        lease.release()
    assert 0.06 < counts["canary"] / 2000 < 0.14


def test_weighted_ignores_zero_weight_targets_and_unhealthy_ones() -> None:
    router = make_router(
        route("weighted", target("on", weight=1), target("off", weight=0)), failure_threshold=1
    )
    assert all(router.route(P, "m").endpoint.deployment_id == "on" for _ in range(20))
    router.report("on-0", ok=False)
    with pytest.raises(ModelNotReadyError):
        router.route(P, "m")  # zero-weight target is never used, even as the last resort


@given(
    weights=st.lists(st.integers(0, 5), min_size=1, max_size=4),
    priorities=st.lists(st.integers(0, 3), min_size=4, max_size=4),
    policy=st.sampled_from(["round_robin", "least_connections", "weighted", "priority"]),
    seed=st.integers(0, 10_000),
)
def test_a_chosen_endpoint_always_belongs_to_the_healthy_set(
    weights: list[int], priorities: list[int], policy: str, seed: int
) -> None:
    targets = [
        RouteTarget(f"d{i}", (ep(f"d{i}"),), weight=w, priority=priorities[i])
        for i, w in enumerate(weights)
    ]
    healthy = {t.deployment_id: list(t.endpoints) for t in targets[::2]}  # every other one
    chosen = choose_endpoint(
        route(policy, *targets),
        healthy,
        in_flight=lambda _id: 0,
        round_robin=RoundRobin(),
        rng=random.Random(seed),
    )
    allowed = {e.id for eps in healthy.values() for e in eps}
    assert chosen is None or chosen.id in allowed


# --------------------------------------------------------------------- availability
def test_unknown_model_versus_model_without_ready_endpoints() -> None:
    router = make_router(route("round_robin", RouteTarget("a", ())))
    with pytest.raises(ModelNotFoundError):
        router.route(P, "missing")
    with pytest.raises(ModelNotFoundError):
        router.route("prj_other", "m")  # routes are per project
    with pytest.raises(ModelNotReadyError) as exc:
        router.route(P, "m")
    assert exc.value.headers == {"Retry-After": "5"}
    assert isinstance(ModelNotFoundError("x"), NotFoundError)


def test_exclude_skips_endpoints_already_tried() -> None:
    router = make_router(route("round_robin", target("a", 2)))
    lease = router.route(P, "m", exclude=frozenset({"a-0"}))
    assert lease.endpoint.id == "a-1"
    with pytest.raises(ModelNotReadyError):
        router.route(P, "m", exclude=frozenset({"a-0", "a-1"}))


def test_in_flight_is_counted_and_release_is_idempotent() -> None:
    router = make_router(route("round_robin", target("a")))
    lease = router.route(P, "m")
    assert router.in_flight("a-0") == 1
    lease.release()
    lease.release()
    assert router.in_flight("a-0") == 0


# ------------------------------------------------------------------ circuit breaker
class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_breaker_opens_after_threshold_probes_once_after_cooldown_and_recovers() -> None:
    clock = Clock()
    b = CircuitBreaker(failure_threshold=3, cooldown_seconds=30, monotonic=clock)
    for _ in range(2):
        b.failure("e")
    assert b.allows("e")
    b.failure("e")
    assert b.is_open("e")
    assert not b.allows("e")

    clock.t = 31
    assert b.allows("e")  # half-open
    b.begin("e")
    assert not b.allows("e")  # only one probe at a time
    b.failure("e")  # probe failed: back to open with a fresh cooldown
    clock.t = 40
    assert not b.allows("e")
    clock.t = 62
    assert b.allows("e")
    b.begin("e")
    b.success("e")
    assert b.allows("e")
    assert not b.is_open("e")


def test_success_resets_the_consecutive_failure_count() -> None:
    b = CircuitBreaker(failure_threshold=2)
    b.failure("e")
    b.success("e")
    b.failure("e")
    assert not b.is_open("e")


def test_forget_drops_state_of_vanished_endpoints() -> None:
    b = CircuitBreaker(failure_threshold=1)
    b.failure("gone")
    b.failure("kept")
    b.forget({"kept"})
    assert not b.is_open("gone")
    assert b.is_open("kept")


# ------------------------------------------------------------------------ snapshot
def test_snapshot_lists_only_names_with_ready_endpoints_per_project() -> None:
    snap = Snapshot(
        {
            (P, "up"): route("round_robin", target("a"), name="up"),
            (P, "down"): route("round_robin", RouteTarget("b", ()), name="down"),
            ("prj_2", "other"): route("round_robin", target("c"), name="other"),
        }
    )
    assert snap.visible_names(P) == ["up"]
    assert snap.visible_names("prj_2") == ["other"]
    assert snap.route(P, "down") is not None


async def test_registry_refreshes_on_invalidate_and_survives_loader_errors() -> None:
    loads = 0
    fail = False

    async def loader() -> Snapshot:
        nonlocal loads
        loads += 1
        if fail:
            raise ConnectionError("db down")
        return Snapshot({(P, f"m{loads}"): route("round_robin", target("a"), name=f"m{loads}")})

    registry = CachedEndpointRegistry(loader)
    assert not registry.loaded
    stop = asyncio.Event()
    task = asyncio.create_task(registry.run(stop, interval_seconds=60))
    try:
        await _until(lambda: registry.loaded)
        first = registry.snapshot()
        assert (P, "m1") in first.routes

        registry.invalidate()  # a change notification arrived
        await _until(lambda: (P, "m2") in registry.snapshot().routes)

        fail = True
        registry.invalidate()
        await _until(lambda: loads >= 3)
        assert (P, "m2") in registry.snapshot().routes  # keeps serving the last good snapshot
    finally:
        stop.set()
        registry.invalidate()
        await asyncio.wait_for(task, 5)


async def _until(predicate) -> None:  # type: ignore[no-untyped-def]
    async with asyncio.timeout(5):
        while not predicate():  # noqa: ASYNC110 - polling a state change in a test
            await asyncio.sleep(0.01)
