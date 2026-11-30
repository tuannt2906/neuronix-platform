"""The router: resolves a model name to a healthy endpoint and tracks in-flight requests."""

import asyncio
import contextlib
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from neuronix.core.logging import get_logger
from neuronix.router.domain import (
    Endpoint,
    ModelNotFoundError,
    ModelNotReadyError,
    RoundRobin,
    Snapshot,
    choose_endpoint,
)

_log = get_logger(__name__)
Loader = Callable[[], Awaitable[Snapshot]]


class CircuitBreaker:
    """Passive health: stop sending to an endpoint that keeps failing, probe it again later."""

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        cooldown_seconds: float = 30.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._now = monotonic
        self._failures: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}
        self._probing: set[str] = set()

    def allows(self, endpoint_id: str) -> bool:
        """May a request be sent? No side effects: call ``begin`` on the endpoint chosen."""
        opened = self._opened_at.get(endpoint_id)
        if opened is None:
            return True
        return self._now() - opened >= self._cooldown and endpoint_id not in self._probing

    def begin(self, endpoint_id: str) -> None:
        """Mark a half-open endpoint as being probed so only one request tests it at a time."""
        if endpoint_id in self._opened_at:
            self._probing.add(endpoint_id)

    def success(self, endpoint_id: str) -> None:
        self._failures.pop(endpoint_id, None)
        self._opened_at.pop(endpoint_id, None)
        self._probing.discard(endpoint_id)

    def failure(self, endpoint_id: str) -> None:
        self._probing.discard(endpoint_id)
        count = self._failures.get(endpoint_id, 0) + 1
        self._failures[endpoint_id] = count
        if count >= self._threshold:
            self._opened_at[endpoint_id] = self._now()

    def is_open(self, endpoint_id: str) -> bool:
        return endpoint_id in self._opened_at

    def forget(self, live_ids: set[str]) -> None:
        """Drop state of endpoints that no longer exist."""
        for table in (self._failures, self._opened_at):
            for key in list(table):
                if key not in live_ids:
                    del table[key]
        self._probing &= live_ids


class CachedEndpointRegistry:
    """Holds the latest snapshot in memory; refreshed on a timer and on invalidation."""

    def __init__(self, loader: Loader) -> None:
        self._loader = loader
        self._snapshot = Snapshot()
        self._wake = asyncio.Event()
        self.loaded = False

    def snapshot(self) -> Snapshot:
        return self._snapshot

    async def refresh(self) -> None:
        self._snapshot = await self._loader()
        self.loaded = True

    def invalidate(self) -> None:
        """Ask the refresh loop to reload now (called when a change notification arrives)."""
        self._wake.set()

    async def run(self, stop: asyncio.Event, interval_seconds: float) -> None:
        while not stop.is_set():
            try:
                await self.refresh()
            except Exception:
                _log.exception("endpoint_snapshot_refresh_failed")  # keep serving the old one
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(interval_seconds):
                    await asyncio.wait(
                        {asyncio.create_task(stop.wait()), asyncio.create_task(self._wake.wait())},
                        return_when=asyncio.FIRST_COMPLETED,
                    )


@dataclass
class Lease:
    """An in-flight request on an endpoint. ``release`` is idempotent."""

    endpoint: Endpoint
    _router: "Router"
    _released: bool = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._router._in_flight[self.endpoint.id] -= 1


class Router:
    def __init__(
        self,
        registry: CachedEndpointRegistry,
        breaker: CircuitBreaker | None = None,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self._registry = registry
        self.breaker = breaker or CircuitBreaker()
        self._rng = rng or random.Random()  # noqa: S311 - load balancing, not security
        self._rr = RoundRobin()
        self._in_flight: dict[str, int] = {}

    def in_flight(self, endpoint_id: str) -> int:
        return self._in_flight.get(endpoint_id, 0)

    def route(self, project_id: str, name: str, *, exclude: frozenset[str] = frozenset()) -> Lease:
        """Pick a healthy endpoint for ``name`` or raise why none is available."""
        route = self._registry.snapshot().route(project_id, name)
        if route is None:
            raise ModelNotFoundError(f"model {name!r} not found")
        healthy = {
            t.deployment_id: [
                e for e in t.endpoints if e.id not in exclude and self.breaker.allows(e.id)
            ]
            for t in route.targets
        }
        endpoint = choose_endpoint(
            route, healthy, in_flight=self.in_flight, round_robin=self._rr, rng=self._rng
        )
        if endpoint is None:
            raise ModelNotReadyError(
                f"model {name!r} has no ready endpoint", headers={"Retry-After": "5"}
            )
        self.breaker.begin(endpoint.id)
        self._in_flight[endpoint.id] = self.in_flight(endpoint.id) + 1
        return Lease(endpoint, self)

    def report(self, endpoint_id: str, *, ok: bool) -> None:
        (self.breaker.success if ok else self.breaker.failure)(endpoint_id)
