"""The real composition root against real Postgres and Redis (no mocks of either)."""

import asyncio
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
        {
            "NEURONIX_DATABASE_URL": database_url,
            "NEURONIX_REDIS_URL": redis_url,
            "NEURONIX_API_KEY_PEPPER": "wiring-test-pepper-0123456789",
            "S3_KEY": "k",
            "S3_SECRET": "s",
        }
    )


def api_settings() -> Settings:
    # The S3 client connects lazily, so an unreachable endpoint is fine for readiness tests.
    return Settings(
        storage={
            "endpoint_url": "http://127.0.0.1:1",
            "access_key_ref": "env://S3_KEY",
            "secret_key_ref": "env://S3_SECRET",
        }
    )


@pytest.fixture
async def api(database_url: str, redis_url: str) -> AsyncIterator[httpx.AsyncClient]:
    app = build_api_app(api_settings(), provider(database_url, redis_url))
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


async def test_gateway_is_ready_once_its_snapshot_has_loaded(gateway: httpx.AsyncClient) -> None:
    assert (await gateway.get("/health")).status_code == 200
    async with asyncio.timeout(10):
        while (r := await gateway.get("/ready")).status_code != 200:  # noqa: ASYNC110 - polling
            await asyncio.sleep(0.1)
    assert r.json() == {
        "status": "ready",
        "checks": {"database": "ok", "redis": "ok", "endpoints": "ok"},
    }
    assert (await gateway.get("/v1/models")).status_code == 401  # the API is authenticated


async def test_api_reports_not_ready_when_redis_is_unreachable(database_url: str) -> None:
    app = build_api_app(api_settings(), provider(database_url, "redis://127.0.0.1:1/0"))
    async for c in client_for(app):
        assert (await c.get("/health")).status_code == 200  # liveness unaffected
        r = await c.get("/ready")
        assert r.status_code == 503
        assert r.json()["checks"] == {"database": "ok", "redis": "failed"}


async def test_api_reports_not_ready_when_database_is_unreachable(redis_url: str) -> None:
    bad_db = "postgresql+asyncpg://nobody:nope@127.0.0.1:1/none"
    app = build_api_app(api_settings(), provider(bad_db, redis_url))
    async for c in client_for(app):
        r = await c.get("/ready")
        assert r.status_code == 503
        assert r.json()["checks"] == {"database": "failed", "redis": "ok"}
        assert "nope" not in r.text  # credentials never echoed


async def test_api_refuses_to_start_without_storage_or_pepper(
    database_url: str, redis_url: str
) -> None:
    from neuronix.core.errors import ConfigurationError

    app = build_api_app(Settings(), provider(database_url, redis_url))  # no storage endpoint
    with pytest.raises(ConfigurationError, match=r"storage.endpoint_url"):
        async with app.router.lifespan_context(app):
            pass

    no_pepper = EnvFileSecretProvider(
        {
            "NEURONIX_DATABASE_URL": database_url,
            "NEURONIX_REDIS_URL": redis_url,
            "S3_KEY": "k",
            "S3_SECRET": "s",
        }
    )
    from neuronix.config.secrets import SecretResolutionError

    app2 = build_api_app(api_settings(), no_pepper)
    with pytest.raises(SecretResolutionError, match="NEURONIX_API_KEY_PEPPER"):
        async with app2.router.lifespan_context(app2):
            pass
