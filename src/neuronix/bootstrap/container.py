"""Explicit wiring per process role. No DI framework: every dependency is visible here.

Resources (DB engine, Redis client, S3 client) are opened in the role's lifespan so that a missing
secret fails startup loudly instead of surfacing on the first request.
"""

import asyncio
import os
import secrets
import signal
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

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
from neuronix.database.uow import SqlUnitOfWork
from neuronix.gateway.app import create_app as create_gateway_app
from neuronix.monitoring.metrics import HttpMetrics
from neuronix.workers.adapters.pg_leader import PgAdvisoryLock
from neuronix.workers.handlers import default_handlers
from neuronix.workers.job_queue import JobMetrics, JobRunner
from neuronix.workers.leader import LockLeaderElector
from neuronix.workers.main import run_worker

_log = get_logger(__name__)


@dataclass
class _Resources:
    engine: AsyncEngine | None = None
    redis: Redis | None = None


def _need[T](resource: T | None, name: str) -> T:
    if resource is None:
        raise DependencyUnavailableError(f"{name} is not initialised")
    return resource


async def resolve_dsn(settings: Settings, secrets_provider: SecretProvider) -> str:
    return (await secrets_provider.resolve(settings.database.dsn_ref)).get_secret_value()


async def _close_all(built: Built) -> None:
    for closer in built.closers:
        await closer.aclose()


def build_api_app(settings: Settings, secrets_provider: SecretProvider | None = None) -> FastAPI:
    provider = secrets_provider or EnvFileSecretProvider()
    res = _Resources()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        res.engine = create_engine(await resolve_dsn(settings, provider), settings.database)
        redis_url = (await provider.resolve(settings.redis.url_ref)).get_secret_value()
        res.redis = Redis.from_url(redis_url)
        built = await build_services(
            settings, provider, create_session_factory(res.engine), SystemClock()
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


def build_gateway_app(
    settings: Settings, secrets_provider: SecretProvider | None = None
) -> FastAPI:
    provider = secrets_provider or EnvFileSecretProvider()
    res = _Resources()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        redis_url = (await provider.resolve(settings.redis.url_ref)).get_secret_value()
        res.redis = Redis.from_url(redis_url)
        try:
            yield
        finally:
            await res.redis.aclose()

    async def check_redis() -> None:
        await _need(res.redis, "redis").ping()

    return create_gateway_app(
        settings=settings,
        readiness_checks={"redis": check_redis},
        metrics=HttpMetrics("gateway"),
        lifespan=lifespan,
    )


def _worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"


async def run_worker_process(
    settings: Settings, secrets_provider: SecretProvider | None = None
) -> None:
    provider = secrets_provider or EnvFileSecretProvider()
    engine = create_engine(await resolve_dsn(settings, provider), settings.database)
    session_factory = create_session_factory(engine)
    registry = CollectorRegistry()
    w = settings.worker

    built = await build_services(settings, provider, session_factory, SystemClock())
    handlers = {**default_handlers(), **{h.kind: h for h in built.handlers}}

    start_http_server(w.metrics_port, addr=w.metrics_host, registry=registry)
    runner = JobRunner(
        uow_factory=lambda: SqlUnitOfWork(session_factory),
        handlers=handlers,
        clock=SystemClock(),
        worker_id=_worker_id(),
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

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - Windows event loops
            signal.signal(sig, lambda *_: stop.set())

    _log.info("worker_started", metrics_port=w.metrics_port, handlers=sorted(handlers))
    try:
        await run_worker(runner=runner, elector=elector, registry=registry, stop=stop)
    finally:
        await _close_all(built)
        await engine.dispose()
