import json
import logging

import httpx
import pytest
from fastapi import FastAPI

from neuronix.core.context import current_request_id
from neuronix.core.logging import configure_logging
from neuronix.monitoring.metrics import HttpMetrics
from neuronix.monitoring.middleware import (
    AccessLogMiddleware,
    MetricsMiddleware,
    RequestIdMiddleware,
)


async def test_access_log_carries_request_id_route_status_and_duration(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(level="DEBUG", fmt="json", service="t")
    app = FastAPI()

    @app.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        return {"id": item_id}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {}

    @app.get("/err")
    async def err() -> None:
        raise RuntimeError("x")

    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestIdMiddleware)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        await c.get("/items/42", headers={"X-Request-ID": "rid-42"})
        await c.get("/health")
        await c.get("/err")

    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    access = [x for x in lines if x["event"] == "http_request"]
    first = access[0]
    assert (first["method"], first["path"], first["route"], first["status"]) == (
        "GET",
        "/items/42",
        "/items/{item_id}",
        200,
    )
    assert first["request_id"] == "rid-42"
    assert first["level"] == "info"
    assert first["duration_ms"] >= 0
    assert access[1]["path"] == "/health"
    assert access[1]["level"] == "debug"  # probes are quiet
    assert access[2]["status"] == 500
    logging.getLogger().handlers.clear()


async def test_request_id_visible_inside_handler_and_cleared_after() -> None:
    app = FastAPI()
    seen: list[str | None] = []

    @app.get("/x")
    async def x() -> dict[str, str]:
        seen.append(current_request_id())
        return {}

    app.add_middleware(RequestIdMiddleware)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/x", headers={"X-Request-ID": "abc-1"})
    assert seen == ["abc-1"]
    assert r.headers["X-Request-ID"] == "abc-1"
    assert current_request_id() is None


async def test_metrics_record_500_when_handler_raises() -> None:
    app = FastAPI()
    metrics = HttpMetrics("t")

    @app.get("/err")
    async def err() -> None:
        raise RuntimeError("x")

    app.add_middleware(MetricsMiddleware, metrics=metrics)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as c:
        assert (await c.get("/err")).status_code == 500
    labels = {"service": "t", "method": "GET", "route": "/err", "status": "500"}
    assert metrics.registry.get_sample_value("neuronix_http_requests_total", labels) == 1
    inflight = metrics.registry.get_sample_value(
        "neuronix_http_inflight_requests", {"service": "t"}
    )
    assert inflight == 0
