"""Explicit wiring per process role. No DI framework: every dependency is visible here.

Resources (DB engine, Redis client, S3 client) are opened in the role's lifespan so that a missing
secret fails startup loudly instead of surfacing on the first request.
"""

import asyncio
import contextlib
import os
import secrets
import signal
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from fastapi import FastAPI
from prometheus_client import CollectorRegistry, start_http_server
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from neuronix.api.app import create_app as create_api_app
from neuronix.bootstrap.services import Built, build_services
from neuronix.config.secrets import EnvFileSecretProvider, SecretProvider
from neuronix.config.settings import Settings
from neuronix.core.clock import SystemClock
from neuronix.core.errors import DependencyUnavailableError
from neuronix.core.logging import get_logger
from neuronix.database.engine import create_engine, create_session_factory, ping
from neuronix.database.repositories.routing import snapshot_loader
from neuronix.database.uow import SqlUnitOfWork
from neuronix.deployment.metrics import DeploymentMetrics
from neuronix.gateway.app import create_app as create_gateway_app
from neuronix.gateway.auth import CachedAuthenticator
from neuronix.gateway.deps import GatewayServices
from neuronix.gateway.limits import RedisRateLimiter
from neuronix.gateway.metrics import InferenceMetrics
from neuronix.gateway.proxy import InferenceProxy, ProxyConfig
from neuronix.gateway.usage import RedisUsageStream
from neuronix.monitoring.metrics import HttpMetrics
from neuronix.router.notify import RedisEndpointNotifier
from neuronix.router.router import CachedEndpointRegistry, CircuitBreaker, Router
from neuronix.security.service import AuthService
from neuronix.workers.adapters.pg_leader import PgAdvisoryLock
from neuronix.workers.handlers import default_handlers
from neuronix.workers.job_queue import JobMetrics, JobRunner
from neuronix.workers.leader import LockLeaderElector
from neuronix.workers.main import run_worker
from neuronix.workers.usage import UsageConsumer

_log = get_logger(__name__)


@dataclass
class _Resources:
    engine: AsyncEngine | None = None
    redis: Redis | None = None
    registry: CachedEndpointRegistry | None = None


async def _upstream_tokens(settings: Settings, provider: SecretProvider) -> dict[str, str]:
    """Tokens the gateway presents to remote clusters' ingresses, by cluster id.

    A configured token that cannot be read stops the gateway at start: serving with routes that
    would all answer 401 is worse than not starting.
    """
    from pathlib import Path

    from neuronix.clusters.catalog import ClusterCatalog

    catalog = ClusterCatalog.from_paths(
        [Path(p) for p in settings.clusters.profile_files],
        Path(settings.clusters.profile_dir) if settings.clusters.profile_dir else None,
    )
    tokens: dict[str, str] = {}
    for profile in catalog.all():
        ref = profile.spec.exposure.upstream_auth.token_ref
        if ref and profile.spec.exposure.mode != "service-dns":
            tokens[profile.name] = (await provider.resolve(ref)).get_secret_value()
    return tokens


def _need[T](resource: T | None, name: str) -> T:
    if resource is None:
        raise DependencyUnavailableError(f"{name} is not initialised")
    return resource


async def resolve_dsn(settings: Settings, secrets_provider: SecretProvider) -> str:
    return (await secrets_provider.resolve(settings.database.dsn_ref)).get_secret_value()


async def _close_all(built: Built) -> None:
    for closer in built.closers:
        await closer.aclose()


# ======================================================================== api
def build_api_app(settings: Settings, secrets_provider: SecretProvider | None = None) -> FastAPI:
    provider = secrets_provider or EnvFileSecretProvider()
    res = _Resources()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        res.engine = create_engine(await resolve_dsn(settings, provider), settings.database)
        redis_url = (await provider.resolve(settings.redis.url_ref)).get_secret_value()
        res.redis = Redis.from_url(redis_url)
        built = await build_services(
            settings, provider, create_session_factory(res.engine), SystemClock(), res.redis
        )
        app.state.services = built.services
        try:
            yield
        finally:
            await _close_all(built)
            await res.redis.aclose()
            await res.engine.dispose()

    async def check_database() -> None:
        await ping(_need(res.engine, "database"))

    async def check_redis() -> None:
        await _need(res.redis, "redis").ping()

    return create_api_app(
        settings=settings,
        readiness_checks={"database": check_database, "redis": check_redis},
        metrics=HttpMetrics("api"),
        lifespan=lifespan,
        management=True,
    )


# ===================================================================== gateway
def build_gateway_app(
    settings: Settings, secrets_provider: SecretProvider | None = None
) -> FastAPI:
    provider = secrets_provider or EnvFileSecretProvider()
    res = _Resources()
    gw = settings.gateway
    metrics = HttpMetrics("gateway")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        res.engine = create_engine(await resolve_dsn(settings, provider), settings.database)
        redis_url = (await provider.resolve(settings.redis.url_ref)).get_secret_value()
        res.redis = Redis.from_url(redis_url)
        sessions = create_session_factory(res.engine)
        clock = SystemClock()
        pepper = (await provider.resolve(settings.security.api_key_pepper_ref)).get_secret_value()
        auth = AuthService(
            uow_factory=lambda: SqlUnitOfWork(sessions),
            pepper=pepper,
            env=settings.env,
            clock=clock,
            last_used_update_seconds=settings.security.last_used_update_seconds,
        )
        upstream_tokens = await _upstream_tokens(settings, provider)
        registry = res.registry = CachedEndpointRegistry(snapshot_loader(sessions, upstream_tokens))
        router = Router(
            registry,
            CircuitBreaker(
                failure_threshold=gw.breaker_failures, cooldown_seconds=gw.breaker_cooldown_seconds
            ),
        )
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(gw.request_timeout_seconds, connect=gw.connect_timeout_seconds),
            limits=httpx.Limits(max_connections=2000, max_keepalive_connections=200),
        )
        inference_metrics = InferenceMetrics(metrics.registry)
        proxy = InferenceProxy(
            router=router,
            client=client,
            config=ProxyConfig(
                first_byte_timeout=gw.first_byte_timeout_seconds,
                idle_timeout=gw.idle_timeout_seconds,
                total_timeout=gw.request_timeout_seconds,
                max_retries=gw.max_retries,
                inject_stream_usage=gw.inject_stream_usage,
            ),
            usage=RedisUsageStream(res.redis),
            metrics=inference_metrics,
            clock=clock,
        )
        app.state.gateway = GatewayServices(
            authenticator=CachedAuthenticator(auth, ttl_seconds=gw.auth_cache_seconds),
            router=router,
            registry=registry,
            proxy=proxy,
            limiter=RedisRateLimiter(res.redis, fail_open=gw.limiter_fail_open),
            default_rpm=gw.default_rpm,
            default_tpm=gw.default_tpm,
            default_concurrency=gw.default_concurrency,
            slot_ttl_seconds=gw.request_timeout_seconds + 60,
            metrics=inference_metrics,
            max_body_bytes=gw.max_body_mib * 1024 * 1024,
        )
        stop = asyncio.Event()
        notifier = RedisEndpointNotifier(res.redis)
        tasks = [
            asyncio.create_task(registry.run(stop, gw.router_refresh_seconds), name="snapshot"),
            asyncio.create_task(notifier.listen(registry.invalidate, stop), name="notify"),
        ]
        try:
            yield
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            await proxy.aclose()
            await client.aclose()
            await res.redis.aclose()
            await res.engine.dispose()

    async def check_database() -> None:
        await ping(_need(res.engine, "database"))

    async def check_redis() -> None:
        await _need(res.redis, "redis").ping()

    async def check_endpoints() -> None:
        if not _need(res.registry, "endpoint registry").loaded:
            raise DependencyUnavailableError("the endpoint snapshot has not loaded yet")

    return create_gateway_app(
        settings=settings,
        readiness_checks={
            "database": check_database,
            "redis": check_redis,
            "endpoints": check_endpoints,
        },
        metrics=metrics,
        lifespan=lifespan,
        inference_routes=True,
    )


# ===================================================================== worker
def _worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"


async def run_worker_process(
    settings: Settings, secrets_provider: SecretProvider | None = None
) -> None:
    provider = secrets_provider or EnvFileSecretProvider()
    engine = create_engine(await resolve_dsn(settings, provider), settings.database)
    session_factory = create_session_factory(engine)
    redis_url = (await provider.resolve(settings.redis.url_ref)).get_secret_value()
    redis = Redis.from_url(redis_url)
    registry = CollectorRegistry()
    w, c = settings.worker, settings.controller

    built = await build_services(
        settings,
        provider,
        session_factory,
        SystemClock(),
        redis,
        deployment_metrics=DeploymentMetrics(registry),
    )
    handlers = {**default_handlers(), **{h.kind: h for h in built.handlers}}
    if not built.catalog.all():
        _log.warning(
            "no_cluster_profiles", hint="set clusters.profile_files or clusters.profile_dir"
        )

    start_http_server(w.metrics_port, addr=w.metrics_host, registry=registry)
    worker_id = _worker_id()
    runner = JobRunner(
        uow_factory=lambda: SqlUnitOfWork(session_factory),
        handlers=handlers,
        clock=SystemClock(),
        worker_id=worker_id,
        batch_size=w.job_batch_size,
        lease_seconds=w.job_lease_seconds,
        backoff_base_seconds=w.job_backoff_base_seconds,
        backoff_cap_seconds=w.job_backoff_cap_seconds,
        poll_interval_seconds=w.poll_interval_seconds,
        metrics=JobMetrics(registry),
    )
    elector = LockLeaderElector(
        PgAdvisoryLock(engine, w.leader_lock_name),
        retry_seconds=w.leader_retry_seconds,
        heartbeat_seconds=w.leader_heartbeat_seconds,
    )
    usage = UsageConsumer(
        stream=RedisUsageStream(redis),
        uow_factory=lambda: SqlUnitOfWork(session_factory),
        consumer=worker_id,
    )

    async def reconcile_loop(stop: asyncio.Event) -> None:
        await built.reconciler.run(
            stop, resync_seconds=c.resync_seconds, cluster_sync_seconds=c.cluster_sync_seconds
        )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - Windows event loops
            signal.signal(sig, lambda *_: stop.set())

    _log.info(
        "worker_started",
        metrics_port=w.metrics_port,
        handlers=sorted(handlers),
        clusters=[p.name for p in built.catalog.all()],
    )
    try:
        await run_worker(
            runner=runner,
            elector=elector,
            registry=registry,
            stop=stop,
            leader_work=reconcile_loop,
            background=[usage.run],
        )
    finally:
        await _close_all(built)
        await redis.aclose()
        await engine.dispose()
