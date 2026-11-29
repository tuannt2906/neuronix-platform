from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from neuronix.api.app import create_app
from neuronix.config.settings import Settings
from neuronix.core.errors import ConflictError, NotFoundError
from neuronix.core.health import ReadinessCheck
from neuronix.monitoring.metrics import HttpMetrics


async def ok() -> None:
    return None


async def down() -> None:
    raise ConnectionError("postgres://user:pw@10.0.0.5/db unreachable")


def build(checks: Mapping[str, ReadinessCheck] | None = None, **settings: Any) -> FastAPI:
    app = create_app(
        settings=Settings(**settings),
        readiness_checks=checks if checks is not None else {"database": ok},
        metrics=HttpMetrics("api"),
    )

    @app.get("/boom/platform")
    async def platform() -> None:
        raise NotFoundError("model mdl_1 not found", details={"model_id": "mdl_1"})

    @app.get("/boom/conflict")
    async def conflict() -> None:
        raise ConflictError()

    @app.get("/boom/crash")
    async def crash() -> None:
        raise RuntimeError("secret internal detail")

    @app.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        return {"id": item_id}

    return app


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=build(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_health(client: httpx.AsyncClient) -> None:
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_ready_ok(client: httpx.AsyncClient) -> None:
    r = await client.get("/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "checks": {"database": "ok"}}


async def test_ready_503_without_leaking_error_text() -> None:
    transport = httpx.ASGITransport(app=build({"database": down, "redis": ok}))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/ready")
    assert r.status_code == 503
    assert r.json() == {"status": "not_ready", "checks": {"database": "failed", "redis": "ok"}}
    assert "postgres://" not in r.text


async def test_request_id_generated_and_echoed(client: httpx.AsyncClient) -> None:
    r = await client.get("/health")
    assert r.headers["X-Request-ID"].startswith("req_")
    r2 = await client.get("/health", headers={"X-Request-ID": "trace-123"})
    assert r2.headers["X-Request-ID"] == "trace-123"


async def test_unsafe_request_id_is_replaced(client: httpx.AsyncClient) -> None:
    r = await client.get("/health", headers={"X-Request-ID": "bad id with spaces"})
    assert r.headers["X-Request-ID"].startswith("req_")


async def test_platform_error_is_problem_json(client: httpx.AsyncClient) -> None:
    r = await client.get("/boom/platform", headers={"X-Request-ID": "rid-1"})
    assert r.status_code == 404
    assert r.headers["content-type"] == "application/problem+json"
    body = r.json()
    assert body["code"] == "not_found"
    assert body["status"] == 404
    assert body["detail"] == "model mdl_1 not found"
    assert body["details"] == {"model_id": "mdl_1"}
    assert body["request_id"] == "rid-1"
    assert body["type"] == "urn:neuronix:problem:not_found"


async def test_conflict_maps_to_409(client: httpx.AsyncClient) -> None:
    assert (await client.get("/boom/conflict")).status_code == 409


async def test_unhandled_exception_is_500_without_detail(client: httpx.AsyncClient) -> None:
    r = await client.get("/boom/crash")
    assert r.status_code == 500
    assert r.headers["content-type"] == "application/problem+json"
    assert r.json()["code"] == "internal_error"
    assert "secret internal detail" not in r.text
    assert r.json()["request_id"]


async def test_validation_error_is_400_problem(client: httpx.AsyncClient) -> None:
    r = await client.get("/items/not-an-int")
    assert r.status_code == 400
    body = r.json()
    assert body["code"] == "invalid_request"
    assert body["errors"][0]["loc"] == ["path", "item_id"]


async def test_unknown_route_is_404_problem(client: httpx.AsyncClient) -> None:
    r = await client.get("/nope")
    assert r.status_code == 404
    assert r.headers["content-type"] == "application/problem+json"
    assert r.json()["code"] == "not_found"


async def test_metrics_use_route_templates_not_raw_paths(client: httpx.AsyncClient) -> None:
    await client.get("/items/1")
    await client.get("/items/2")
    await client.get("/nope/1/2/3")
    text = (await client.get("/metrics")).text
    assert 'route="/items/{item_id}"' in text
    assert 'route="unmatched"' in text
    assert "/items/1" not in text
    assert "/nope/1/2/3" not in text
    assert 'neuronix_build_info{service="api"' in text
    assert 'status="200"' in text


async def test_openapi_location_and_docs_toggle() -> None:
    async def status(path: str, **settings: Any) -> int:
        transport = httpx.ASGITransport(app=build(**settings))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return (await c.get(path)).status_code

    assert await status("/api/v1/openapi.json") == 200
    assert await status("/api/v1/openapi.json", api={"docs_enabled": False}) == 404
