"""The real composition root against real Postgres and Redis (no mocks of either)."""

from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI

from neuronix.bootstrap.container import build_api_app, build_gateway_app
from neuronix.config.secrets import EnvFileSecretProvider
from neuronix.config.settings import Settings


async def client_for(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    # httpx.ASGITransport does not run lifespan events, so run them explicitly.
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        yield c


def provider(database_url: str, redis_url: str) -> EnvFileSecretProvider:
    return EnvFileSecretProvider(
        {"NEURONIX_DATABASE_URL": database_url, "NEURONIX_REDIS_URL": redis_url}
    )


@pytest.fixture
async def api(database_url: str, redis_url: str) -> AsyncIterator[httpx.AsyncClient]:
    app = build_api_app(Settings(), provider(database_url, redis_url))
    async for c in client_for(app):
        yield c


@pytest.fixture
async def gateway(database_url: str, redis_url: str) -> AsyncIterator[httpx.AsyncClient]:
    app = build_gateway_app(Settings(), provider(database_url, redis_url))
    async for c in client_for(app):
        yield c


async def test_api_is_ready_with_database_and_redis(api: httpx.AsyncClient) -> None:
    assert (await api.get("/health")).status_code == 200
    r = await api.get("/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "checks": {"database": "ok", "redis": "ok"}}


async def test_gateway_is_ready_with_redis(gateway: httpx.AsyncClient) -> None:
    assert (await gateway.get("/health")).status_code == 200
    r = await gateway.get("/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "checks": {"redis": "ok"}}
    assert (await gateway.get("/v1/models")).json() == {"object": "list", "data": []}


async def test_api_reports_not_ready_when_redis_is_unreachable(database_url: str) -> None:
    app = build_api_app(Settings(), provider(database_url, "redis://127.0.0.1:1/0"))
    async for c in client_for(app):
        assert (await c.get("/health")).status_code == 200  # liveness unaffected
        r = await c.get("/ready")
        assert r.status_code == 503
        assert r.json()["checks"] == {"database": "ok", "redis": "failed"}


async def test_api_reports_not_ready_when_database_is_unreachable(redis_url: str) -> None:
    bad_db = "postgresql+asyncpg://nobody:nope@127.0.0.1:1/none"
    app = build_api_app(Settings(), provider(bad_db, redis_url))
    async for c in client_for(app):
        r = await c.get("/ready")
        assert r.status_code == 503
        assert r.json()["checks"] == {"database": "failed", "redis": "ok"}
        assert "nope" not in r.text  # credentials never echoed
