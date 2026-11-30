"""Phase 3 exit scenario on real PostgreSQL and Redis, with no cluster and no GPU.

API -> deployment -> controller (against a scripted cluster whose replicas are the in-process mock
runtime) -> routing snapshot -> gateway streaming chat -> usage stream -> usage_records -> API.
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
import yaml
from fastapi import FastAPI
from openai import AsyncOpenAI, AuthenticationError, NotFoundError
from prometheus_client import CollectorRegistry
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.s3_fixtures import S3Endpoint

from neuronix.api.app import create_app as create_api
from neuronix.bootstrap.services import Built, build_services
from neuronix.clusters.adapters.fake import FakeClusterAdapter, FakeClusterFactory
from neuronix.config.secrets import EnvFileSecretProvider
from neuronix.config.settings import Settings
from neuronix.core.clock import SystemClock
from neuronix.database.engine import create_session_factory
from neuronix.database.repositories.routing import snapshot_loader
from neuronix.database.uow import SqlUnitOfWork
from neuronix.gateway.app import create_app as create_gateway
from neuronix.gateway.auth import CachedAuthenticator
from neuronix.gateway.deps import GatewayServices
from neuronix.gateway.limits import RedisRateLimiter
from neuronix.gateway.metrics import InferenceMetrics
from neuronix.gateway.proxy import InferenceProxy, ProxyConfig
from neuronix.gateway.usage import RedisUsageStream
from neuronix.models.domain import Model, ModelVersion, Task, VersionSource, VersionStatus
from neuronix.router.router import CachedEndpointRegistry, CircuitBreaker, Router
from neuronix.runtimes.http import HttpxServingHttp
from neuronix.runtimes.mock.server import MockConfig, build_mock_app
from neuronix.security.domain import Role
from neuronix.workers.usage import UsageConsumer

PEPPER = "serving-flow-pepper-0123456789"
REPLICA = "http://mock-0"
PROFILE = {
    "apiVersion": "neuronix.io/v1alpha1",
    "kind": "ClusterProfile",
    "metadata": {"name": "e2e"},
    "spec": {
        "adapter": "fake",
        "environment": "test",
        "gpuClasses": [{"name": "cpu-mock", "resourceName": "none", "memoryGiB": 1}],
    },
}


class Replicas(httpx.AsyncBaseTransport):
    """Routes a replica's host name to an in-process mock-runtime app serving that model."""

    def __init__(self) -> None:
        self.apps: dict[str, httpx.ASGITransport] = {}
        self.down: set[str] = set()  # hosts whose connections are refused

    def add(self, host: str, served_model: str) -> None:
        app = build_mock_app(
            MockConfig(served_model=served_model, ttft_ms=0, tpot_ms=0, output_tokens=4)
        )
        self.apps[host] = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in self.down:
            raise httpx.ConnectError("connection refused")
        return await self.apps[request.url.host].handle_async_request(request)


@dataclass
class Platform:
    api: httpx.AsyncClient
    gateway: httpx.AsyncClient
    built: Built
    cluster: FakeClusterAdapter
    registry: CachedEndpointRegistry
    consumer: UsageConsumer
    replicas: Replicas
    redis: Redis
    admin: dict[str, str]
    project_id: str
    sessions: async_sessionmaker[AsyncSession]
    gateway_app: FastAPI
    router: Router
    factory: FakeClusterFactory

    @property
    def cluster_b(self) -> FakeClusterAdapter:
        return self.factory.for_cluster(self.built.catalog.get("e2e-b"))

    def router_endpoint_ids(self, deployment_id: str) -> set[str]:
        """Endpoint ids of a deployment as the router currently sees them."""
        snapshot = self.registry.snapshot()
        return {
            e.id
            for route in snapshot.routes.values()
            for t in route.targets
            if t.deployment_id == deployment_id
            for e in t.endpoints
        }

    async def settle(self, dep_id: str, passes: int = 3) -> None:
        for _ in range(passes):
            await self.built.reconciler.reconcile(dep_id)
        await self.registry.refresh()

    async def drain_usage(self) -> int:
        total = 0
        while n := await self.consumer.run_once():
            total += n
        return total


@pytest.fixture
async def platform(
    engine: AsyncEngine, redis_url: str, s3_endpoint: S3Endpoint, tmp_path: Path
) -> AsyncIterator[Platform]:
    profile_file = tmp_path / "e2e.yaml"
    profile_file.write_text(yaml.safe_dump(PROFILE), encoding="utf-8")
    profile_file_b = tmp_path / "e2e-b.yaml"
    profile_b = {**PROFILE, "metadata": {"name": "e2e-b"}}
    profile_file_b.write_text(yaml.safe_dump(profile_b), encoding="utf-8")
    settings = Settings(
        env="test",
        storage={
            "endpoint_url": s3_endpoint.url,
            "bucket": s3_endpoint.bucket,
            "access_key_ref": "env://S3_KEY",
            "secret_key_ref": "env://S3_SECRET",
        },
        registry={"backend": "none"},
        clusters={"profile_files": [str(profile_file), str(profile_file_b)]},
        runtimes={"mock": {"repository": "neuronix", "tag": "dev"}},
    )
    provider = EnvFileSecretProvider(
        {
            "S3_KEY": s3_endpoint.access_key,
            "S3_SECRET": s3_endpoint.secret_key,
            "NEURONIX_API_KEY_PEPPER": PEPPER,
        }
    )
    sessions = create_session_factory(engine)
    redis = Redis.from_url(redis_url)
    stream_name = f"neuronix:usage:{os.urandom(4).hex()}"

    # the replicas are real mock-runtime apps served in-process
    to_mock = Replicas()
    to_mock.add("mock-0", "chat")
    factory = FakeClusterFactory()
    built = await build_services(
        settings,
        provider,
        sessions,
        SystemClock(),
        redis,
        factory=factory,
        serving_http=HttpxServingHttp(httpx.AsyncClient(transport=to_mock)),
    )
    slug = f"proj-{os.urandom(3).hex()}"
    boot = await built.services.auth.bootstrap_admin(
        project_slug=slug, project_name=slug, admin_name="root"
    )

    registry = CachedEndpointRegistry(snapshot_loader(sessions))
    router = Router(registry, CircuitBreaker())
    metrics = InferenceMetrics(CollectorRegistry())
    usage_stream = RedisUsageStream(redis, stream=stream_name)
    upstream = httpx.AsyncClient(transport=to_mock)
    proxy = InferenceProxy(
        router=router,
        client=upstream,
        config=ProxyConfig(first_byte_timeout=5, idle_timeout=5, total_timeout=10),
        usage=usage_stream,
        metrics=metrics,
        clock=SystemClock(),
    )
    from neuronix.security.service import AuthService  # the gateway authenticates with it too

    auth = built.services.auth
    assert isinstance(auth, AuthService)
    gateway_app = create_gateway(
        settings=settings,
        readiness_checks={},
        services=GatewayServices(
            authenticator=CachedAuthenticator(auth, ttl_seconds=0),
            router=router,
            registry=registry,
            proxy=proxy,
            limiter=RedisRateLimiter(redis),
            default_rpm=0,
        ),
    )
    api_app = create_api(settings=settings, readiness_checks={}, services=built.services)
    consumer = UsageConsumer(
        stream=usage_stream,
        uow_factory=lambda: SqlUnitOfWork(sessions),
        consumer="it",
        block_ms=10,
    )
    await usage_stream.ensure_group()

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=api_app), base_url="http://api") as api,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway_app), base_url="http://gw"
        ) as gw,
    ):
        yield Platform(
            api,
            gw,
            built,
            factory.for_cluster(built.catalog.get("e2e")),
            registry,
            consumer,
            to_mock,
            redis,
            {"Authorization": f"Bearer {boot.key.full_key}"},
            boot.project.id,
            sessions,
            gateway_app,
            router,
            factory,
        )
    await proxy.aclose()
    await upstream.aclose()
    await redis.delete(stream_name)
    await redis.aclose()
    for closer in built.closers:
        await closer.aclose()


async def make_ready_version(p: Platform) -> tuple[str, str]:
    async with SqlUnitOfWork(p.sessions) as uow:
        now = SystemClock().now()
        model = Model(f"mdl_{os.urandom(3).hex()}", p.project_id, "llama", Task.CHAT, now)
        await uow.models.add(model)
        await uow.versions.add(
            ModelVersion(
                f"ver_{os.urandom(3).hex()}",
                model.id,
                "1",
                VersionStatus.READY,
                VersionSource.UPLOAD,
                now,
                artifact_uri="s3://b/models/x/",
                artifact_digest="sha256:1",
            )
        )
        await uow.commit()
        return model.id, "1"


async def deploy(p: Platform, model_id: str, slug: str = "chat", **extra: object) -> str:
    r = await p.api.post(
        "/api/v1/deployments",
        headers=p.admin,
        json={
            "slug": slug,
            "model_id": model_id,
            "version": "1",
            "cluster": "e2e",
            "engine": "mock",
            "gpu_class": "cpu-mock",
            "gpus_per_replica": 0,
            "timeouts": {"drain_seconds": 1},
            **extra,
        },
    )
    assert r.status_code == 202, r.text
    return str(r.json()["id"])


async def bring_up(p: Platform, dep_id: str) -> None:
    await p.settle(dep_id, 1)
    assert p.cluster.workloads[dep_id].spec.args == ("mock-runtime",)
    p.cluster.run(dep_id, scheduled=1, running=1, ready=1, urls=[REPLICA])
    await p.settle(dep_id)


async def used_deployments(p: Platform) -> list[str | None]:
    async with p.sessions() as session:
        rows = await session.execute(text("SELECT deployment_id FROM usage_records ORDER BY id"))
        return [r[0] for r in rows]


CHAT = {"model": "chat", "messages": [{"role": "user", "content": "hello there"}]}


async def test_the_whole_serving_path(platform: Platform) -> None:
    p = platform
    model_id, _ = await make_ready_version(p)

    # no worker has synced yet: creating a deployment must still work (cluster row ensured)
    dep_id = await deploy(p, model_id)
    got = (await p.api.get(f"/api/v1/deployments/{dep_id}", headers=p.admin)).json()
    assert got["state"] == "PENDING"

    # nothing is routable until the controller has verified a serving replica
    await p.registry.refresh()
    not_ready = await p.gateway.post("/v1/chat/completions", json=CHAT, headers=p.admin)
    assert (not_ready.status_code, not_ready.headers["retry-after"]) == (503, "5")

    await bring_up(p, dep_id)
    got = (await p.api.get(f"/api/v1/deployments/{dep_id}", headers=p.admin)).json()
    assert (got["state"], got["ready_replicas"]) == ("READY", 1)

    models = (await p.gateway.get("/v1/models", headers=p.admin)).json()
    assert [m["id"] for m in models["data"]] == ["chat"]

    # non-streaming chat through the gateway
    r = await p.gateway.post("/v1/chat/completions", json=CHAT, headers=p.admin)
    assert r.status_code == 200
    assert r.json()["usage"]["completion_tokens"] == 4

    # streaming chat: chunks in order, usage injected by the gateway and parsed from the stream
    async with p.gateway.stream(
        "POST", "/v1/chat/completions", json={**CHAT, "stream": True}, headers=p.admin
    ) as s:
        assert s.status_code == 200
        lines = [line async for line in s.aiter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    contents = [
        json.loads(line[6:])["choices"][0]["delta"].get("content")
        for line in lines[:-1]
        if json.loads(line[6:]).get("choices")
    ]
    assert len([c for c in contents if c]) == 4  # one chunk per output token

    # usage reaches Postgres through Redis and is visible through the API
    await asyncio.sleep(0.05)
    assert await p.drain_usage() == 3  # the 503 from before the model was ready counts too
    rows = {
        r["group"]: r
        for r in (
            await p.api.get("/api/v1/usage", headers=p.admin, params={"group_by": "model"})
        ).json()
    }
    assert (rows["chat"]["requests"], rows["chat"]["errors"]) == (2, 0)
    assert rows["chat"]["completion_tokens"] == 8
    assert (rows["unknown"]["requests"], rows["unknown"]["errors"]) == (1, 1)

    # an unknown model and an unauthenticated call
    missing = await p.gateway.post(
        "/v1/chat/completions", json={**CHAT, "model": "nope"}, headers=p.admin
    )
    assert missing.status_code == 404
    assert (await p.gateway.post("/v1/chat/completions", json=CHAT)).status_code == 401

    # delete: routing stops first, the workload is removed after the drain, the name is freed
    await p.api.delete(f"/api/v1/deployments/{dep_id}", headers=p.admin)
    await p.built.reconciler.reconcile(dep_id)
    await p.registry.refresh()
    gone = await p.gateway.post("/v1/chat/completions", json=CHAT, headers=p.admin)
    assert gone.status_code == 404  # a deployment being deleted is no longer routable
    assert dep_id in p.cluster.workloads  # still draining
    await asyncio.sleep(1.1)
    await p.built.reconciler.reconcile(dep_id)
    assert dep_id not in p.cluster.workloads
    final = (await p.api.get(f"/api/v1/deployments/{dep_id}", headers=p.admin)).json()
    assert final["state"] == "TERMINATED"
    again = await deploy(p, model_id)  # same slug is free again
    assert again != dep_id


async def test_alias_canary_and_failover_through_the_gateway(platform: Platform) -> None:
    p = platform
    model_id, _ = await make_ready_version(p)
    primary = await deploy(p, model_id, "primary")
    backup = await deploy(p, model_id, "backup")
    p.replicas.add("mock-p", "primary")
    p.replicas.add("mock-b", "backup")
    for dep_id, url in ((primary, "http://mock-p"), (backup, "http://mock-b")):
        await p.settle(dep_id, 1)
        p.cluster.run(dep_id, scheduled=1, running=1, ready=1, urls=[url])
        await p.settle(dep_id)

    alias = await p.api.post(
        "/api/v1/aliases",
        headers=p.admin,
        json={
            "name": "support",
            "routing_policy": "priority",
            "targets": [
                {"deployment_id": primary, "priority": 0},
                {"deployment_id": backup, "priority": 1},
            ],
        },
    )
    assert alias.status_code == 201, alias.text
    await p.registry.refresh()
    body = {**CHAT, "model": "support"}
    assert (
        await p.gateway.post("/v1/chat/completions", json=body, headers=p.admin)
    ).status_code == 200
    await p.drain_usage()
    assert await used_deployments(p) == [primary]  # priority 0 wins while it is healthy

    # the primary's replica stops serving: the controller removes its endpoint, traffic fails over
    p.cluster.run(primary, ready=0)
    await p.settle(primary)
    r = await p.gateway.post("/v1/chat/completions", json=body, headers=p.admin)
    assert r.status_code == 200
    await p.drain_usage()
    assert await used_deployments(p) == [primary, backup]


async def test_each_project_only_sees_its_own_models(platform: Platform) -> None:
    p = platform
    model_id, _ = await make_ready_version(p)
    dep_id = await deploy(p, model_id)
    await bring_up(p, dep_id)

    other = await p.built.services.auth.bootstrap_admin(
        project_slug=f"other-{os.urandom(3).hex()}", project_name="Other", admin_name="o"
    )
    headers = {"Authorization": f"Bearer {other.key.full_key}"}
    r = await p.gateway.post("/v1/chat/completions", json=CHAT, headers=headers)
    assert r.status_code == 404  # no hint that the model exists elsewhere
    assert (await p.gateway.get("/v1/models", headers=headers)).json()["data"] == []
    # a project admin of the other project cannot read it either
    pa = await p.built.services.auth.create_api_key(
        await p.built.services.auth.authenticate(p.admin["Authorization"]),
        project_id=other.project.id,
        service_account="pa",
        role=Role.PROJECT_ADMIN,
    )
    pa_headers = {"Authorization": f"Bearer {pa.full_key}"}
    assert (await p.api.get(f"/api/v1/deployments/{dep_id}", headers=pa_headers)).status_code == 403


async def test_controller_resync_after_a_restart_continues_where_it_stopped(
    platform: Platform,
) -> None:
    p = platform
    model_id, _ = await make_ready_version(p)
    dep_id = await deploy(p, model_id)
    await p.settle(dep_id, 1)
    p.cluster.run(dep_id, scheduled=1, running=1, ready=1, urls=[REPLICA])

    # a brand-new controller process only has the database to go on
    await p.built.reconciler.resync_all()
    await p.built.reconciler.resync_all()
    got = (await p.api.get(f"/api/v1/deployments/{dep_id}", headers=p.admin)).json()
    assert got["state"] == "READY"
    assert p.cluster.apply_calls == 1


async def test_the_openai_sdk_streams_through_the_gateway(platform: Platform) -> None:
    """The Phase 3 exit criterion, with the official SDK over a real local socket."""
    p = platform
    model_id, _ = await make_ready_version(p)
    dep_id = await deploy(p, model_id)
    await bring_up(p, dep_id)

    server = uvicorn.Server(
        uvicorn.Config(p.gateway_app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:  # noqa: ASYNC110 - waiting for the server to bind
                await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        key = p.admin["Authorization"].removeprefix("Bearer ")
        sdk = AsyncOpenAI(base_url=f"http://127.0.0.1:{port}/v1", api_key=key, max_retries=0)

        stream = await sdk.chat.completions.create(
            model="chat",
            messages=[{"role": "user", "content": "hello there"}],
            stream=True,
            stream_options={"include_usage": True},
        )
        chunks = [c async for c in stream]
        words = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices).split()
        assert len(words) == 4
        assert chunks[-1].usage is not None
        assert chunks[-1].usage.completion_tokens == 4

        reply = await sdk.chat.completions.create(
            model="chat", messages=[{"role": "user", "content": "hi"}]
        )
        assert reply.choices[0].message.role == "assistant"
        assert reply.usage is not None
        assert reply.usage.completion_tokens == 4
        assert [m.id async for m in sdk.models.list()] == ["chat"]

        with pytest.raises(NotFoundError):
            await sdk.chat.completions.create(
                model="nope", messages=[{"role": "user", "content": "x"}]
            )
        bad = AsyncOpenAI(
            base_url=f"http://127.0.0.1:{port}/v1", api_key="nx_test_bad", max_retries=0
        )
        with pytest.raises(AuthenticationError):
            await bad.models.list()
    finally:
        server.should_exit = True
        await task


async def test_a_key_quota_set_through_the_api_is_enforced_by_the_gateway(
    platform: Platform,
) -> None:
    p = platform
    model_id, _ = await make_ready_version(p)
    await bring_up(p, await deploy(p, model_id))
    created = await p.api.post(
        "/api/v1/api-keys", headers=p.admin, json={"name": "limited", "quota": {"rpm": 1}}
    )
    assert created.status_code == 201
    limited = {"Authorization": f"Bearer {created.json()['key']}"}

    first = await p.gateway.post("/v1/chat/completions", json=CHAT, headers=limited)
    second = await p.gateway.post("/v1/chat/completions", json=CHAT, headers=limited)
    assert first.status_code == 200
    assert (second.status_code, second.json()["error"]["code"]) == (429, "rate_limit_exceeded")
    assert int(second.headers["retry-after"]) >= 1
    # other keys are unaffected
    assert (
        await p.gateway.post("/v1/chat/completions", json=CHAT, headers=p.admin)
    ).status_code == 200


async def test_a_priority_alias_fails_over_between_two_clusters(platform: Platform) -> None:
    """Phase 6 exit: two clusters registered by configuration only; killing one fails over."""
    p = platform
    model_id, _ = await make_ready_version(p)
    primary = await deploy(p, model_id, "primary", cluster="e2e")
    backup = await deploy(p, model_id, "backup", cluster="e2e-b")
    p.replicas.add("mock-a", "primary")
    p.replicas.add("mock-b", "backup")
    for dep_id, cluster, url in (
        (primary, p.cluster, "http://mock-a"),
        (backup, p.cluster_b, "http://mock-b"),
    ):
        await p.settle(dep_id, 1)
        cluster.run(dep_id, scheduled=1, running=1, ready=1, urls=[url])
        await p.settle(dep_id)
    clusters = (await p.api.get("/api/v1/clusters", headers=p.admin)).json()
    assert {c["id"] for c in clusters} >= {"e2e", "e2e-b"}

    alias = await p.api.post(
        "/api/v1/aliases",
        headers=p.admin,
        json={
            "name": "support",
            "routing_policy": "priority",
            "targets": [
                {"deployment_id": primary, "priority": 0},
                {"deployment_id": backup, "priority": 1},
            ],
        },
    )
    assert alias.status_code == 201, alias.text
    await p.registry.refresh()
    body = {**CHAT, "model": "support"}

    async def call() -> int:
        return (
            await p.gateway.post("/v1/chat/completions", json=body, headers=p.admin)
        ).status_code

    assert await call() == 200
    await p.drain_usage()
    assert await used_deployments(p) == [primary]  # the preferred cluster serves while healthy

    # 1. the cluster's replicas stop answering but the controller cannot see it (its API is
    #    unreachable): the endpoint stays published, so failover has to come from the proxy,
    #    which retries on the next endpoint before the first byte and opens a circuit breaker
    p.cluster.unavailable = True
    p.replicas.down.add("mock-a")
    await p.built.reconciler.reconcile(primary)  # an unreachable cluster leaves state alone
    await p.registry.refresh()
    assert [await call() for _ in range(8)] == [200] * 8  # no client ever sees the outage
    await p.drain_usage()
    served = await used_deployments(p)
    assert served[1:] == [backup] * 8
    assert p.router.breaker.is_open(next(iter(p.router_endpoint_ids(primary))))

    # 2. the controller regains the cluster and sees the replica is gone: the endpoint is withdrawn
    p.cluster.unavailable = False
    p.cluster.run(primary, ready=0)
    await p.settle(primary)
    assert await call() == 200

    # 3. recovery: the replica returns, the breaker's probe succeeds and traffic goes back
    p.replicas.down.discard("mock-a")
    p.cluster.run(primary, scheduled=1, running=1, ready=1, urls=["http://mock-a"])
    await p.settle(primary)
    p.router.breaker.success(next(iter(p.router_endpoint_ids(primary))))
    await p.drain_usage()
    before = len(await used_deployments(p))
    assert await call() == 200
    await p.drain_usage()
    assert (await used_deployments(p))[before:] == [primary]
