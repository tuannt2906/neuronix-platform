from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
import pytest

from neuronix.config.settings import Settings
from neuronix.core.health import ReadinessCheck
from neuronix.gateway.app import create_app
from neuronix.monitoring.metrics import HttpMetrics


async def ok() -> None:
    return None


async def down() -> None:
    raise ConnectionError("redis down")


def make(checks: Mapping[str, ReadinessCheck], **settings: Any) -> httpx.AsyncClient:
    app = create_app(
        settings=Settings(**settings),
        readiness_checks=checks,
        metrics=HttpMetrics("gateway"),
    )

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("internal secret")

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with make({"redis": ok}) as c:
        yield c


async def test_health_ready_metrics(client: httpx.AsyncClient) -> None:
    assert (await client.get("/health")).json() == {"status": "ok"}
    assert (await client.get("/ready")).json() == {"status": "ready", "checks": {"redis": "ok"}}
    assert 'neuronix_build_info{service="gateway"' in (await client.get("/metrics")).text


async def test_not_ready_when_redis_down() -> None:
    async with make({"redis": down}) as c:
        r = await c.get("/ready")
    assert r.status_code == 503
    assert r.json()["checks"] == {"redis": "failed"}


async def test_models_list_is_empty_openai_shape(client: httpx.AsyncClient) -> None:
    r = await client.get("/v1/models")
    assert r.status_code == 200
    assert r.json() == {"object": "list", "data": []}


async def test_errors_use_openai_shape(client: httpx.AsyncClient) -> None:
    r = await client.get("/v1/nothing", headers={"X-Request-ID": "rid-9"})
    assert r.status_code == 404
    assert r.headers["X-Request-ID"] == "rid-9"
    err = r.json()["error"]
    assert err["type"] == "not_found_error"
    assert set(err) == {"message", "type", "code", "param"}


async def test_unhandled_is_server_error_without_detail(client: httpx.AsyncClient) -> None:
    r = await client.get("/boom")
    assert r.status_code == 500
    assert r.json()["error"]["type"] == "server_error"
    assert "internal secret" not in r.text


async def test_gateway_docs_location() -> None:
    async with make({}) as c:
        assert (await c.get("/v1/openapi.json")).status_code == 200
    async with make({}, gateway={"docs_enabled": False}) as c:
        assert (await c.get("/v1/openapi.json")).status_code == 404
