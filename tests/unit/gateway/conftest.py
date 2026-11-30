"""A gateway wired to scripted upstreams (no sockets): routes, proxy, router, usage sink."""

import json
import random
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

import httpx
import pytest
from prometheus_client import CollectorRegistry

from neuronix.config.settings import Settings
from neuronix.core.clock import FrozenClock
from neuronix.gateway.app import create_app
from neuronix.gateway.deps import GatewayServices
from neuronix.gateway.limits import InMemoryRateLimiter, NoLimiter, RateLimiter
from neuronix.gateway.metrics import InferenceMetrics
from neuronix.gateway.proxy import InferenceProxy, ProxyConfig
from neuronix.gateway.usage import InMemoryUsageSink
from neuronix.router.domain import Endpoint, ModelRoute, RouteTarget, Snapshot
from neuronix.router.router import CachedEndpointRegistry, CircuitBreaker, Router
from neuronix.security.domain import (
    ALL_SCOPES,
    Binding,
    Principal,
    Role,
)

PROJECT = "prj_1"
Handler = Callable[[httpx.Request], httpx.Response]


def principal(
    *, role: Role = Role.INFERENCE, rpm: int | None = None, scopes: frozenset[str] = ALL_SCOPES
) -> Principal:
    return Principal(
        id="prn_1",
        name="svc",
        kind="service",
        project_id=PROJECT,
        bindings=frozenset({Binding(PROJECT, role)}),
        scopes=scopes,
        key_id="key_1",
        rate_limit_rpm=rpm,
    )


class FixedAuth:
    def __init__(self, who: Principal | None) -> None:
        self.who = who
        self.calls = 0

    async def authenticate(self, authorization: str | None) -> Principal:
        from neuronix.core.errors import AuthenticationError

        self.calls += 1
        if not authorization or self.who is None:
            raise AuthenticationError()
        return self.who


def chat_ok(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    return httpx.Response(
        200,
        json={
            "id": "c1",
            "model": body["model"],
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        },
    )


@dataclass
class Gateway:
    client: httpx.AsyncClient
    proxy: InferenceProxy
    router: Router
    sink: InMemoryUsageSink
    metrics: InferenceMetrics
    registry: CollectorRegistry
    seen: list[httpx.Request] = field(default_factory=list)
    handler: Handler = chat_ok
    auth: FixedAuth = field(default_factory=lambda: FixedAuth(principal()))

    def serve(self, handler: Handler) -> None:
        self.handler = handler

    async def flush(self) -> None:
        await self.proxy.aclose()

    def metric(self, name: str, **labels: str) -> float:
        value = self.registry.get_sample_value(name, labels)
        return 0.0 if value is None else value


def route_for(
    name: str = "chat", *urls: str, policy: str = "round_robin", dep: str = "dep_1"
) -> ModelRoute:
    eps = tuple(
        Endpoint(f"ep{i}", dep, u, "served-" + name) for i, u in enumerate(urls or ("http://up0",))
    )
    return ModelRoute(name, policy, (RouteTarget(dep, eps),))


@pytest.fixture
async def make_gateway() -> AsyncIterator[Callable[..., Gateway]]:
    created: list[httpx.AsyncClient] = []

    def build(
        *routes: ModelRoute,
        config: ProxyConfig | None = None,
        limiter: RateLimiter | None = None,
        default_rpm: int = 0,
        default_tpm: int = 0,
        default_concurrency: int = 0,
        breaker: CircuitBreaker | None = None,
        max_body_bytes: int = 1024 * 1024,
        auth: FixedAuth | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> Gateway:
        registry = CollectorRegistry()
        metrics = InferenceMetrics(registry)
        snapshot = Snapshot({(PROJECT, r.name): r for r in routes or (route_for(),)})

        async def load() -> Snapshot:
            return snapshot

        endpoints = CachedEndpointRegistry(load)
        endpoints._snapshot = snapshot
        router = Router(endpoints, breaker or CircuitBreaker(), rng=random.Random(1))
        sink = InMemoryUsageSink()
        gateway_box: list[Gateway] = []

        def dispatch(request: httpx.Request) -> httpx.Response:
            gateway_box[0].seen.append(request)
            return gateway_box[0].handler(request)

        upstream = httpx.AsyncClient(transport=transport or httpx.MockTransport(dispatch))
        created.append(upstream)
        proxy = InferenceProxy(
            router=router,
            client=upstream,
            config=config or ProxyConfig(),
            usage=sink,
            metrics=metrics,
            clock=FrozenClock(),
        )
        the_auth = auth or FixedAuth(principal())
        services = GatewayServices(
            authenticator=the_auth,
            router=router,
            registry=endpoints,
            proxy=proxy,
            limiter=limiter or NoLimiter(),
            default_rpm=default_rpm,
            default_tpm=default_tpm,
            default_concurrency=default_concurrency,
            slot_ttl_seconds=30,
            metrics=metrics,
            max_body_bytes=max_body_bytes,
        )
        app = create_app(settings=Settings(), readiness_checks={}, services=services)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://gw",
        )
        created.append(client)
        gateway = Gateway(client, proxy, router, sink, metrics, registry, auth=the_auth)
        gateway_box.append(gateway)
        return gateway

    yield build
    for c in created:
        await c.aclose()


AUTH = {"Authorization": "Bearer nx_test_x"}
__all__ = ["AUTH", "Gateway", "InMemoryRateLimiter", "chat_ok", "principal", "route_for"]
