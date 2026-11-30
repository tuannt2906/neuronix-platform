"""Inference gateway application factory (skeleton)."""

from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager

from fastapi import FastAPI

from neuronix import __version__
from neuronix.config.settings import Settings
from neuronix.core.health import ReadinessCheck
from neuronix.gateway.deps import GatewayServices
from neuronix.gateway.errors import register_error_handlers
from neuronix.gateway.routes import inference
from neuronix.monitoring.metrics import HttpMetrics
from neuronix.monitoring.middleware import (
    AccessLogMiddleware,
    MetricsMiddleware,
    RequestIdMiddleware,
)
from neuronix.monitoring.ops import build_ops_router

Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


def create_app(
    *,
    settings: Settings,
    readiness_checks: Mapping[str, ReadinessCheck],
    metrics: HttpMetrics | None = None,
    lifespan: Lifespan | None = None,
    services: GatewayServices | None = None,
    inference_routes: bool = False,
) -> FastAPI:
    metrics = metrics or HttpMetrics("gateway")
    docs = settings.gateway.docs_enabled
    app = FastAPI(
        title="Neuronix Inference API",
        version=__version__,
        openapi_url="/v1/openapi.json" if docs else None,
        docs_url="/v1/docs" if docs else None,
        redoc_url=None,
        lifespan=lifespan,
    )
    register_error_handlers(app)
    app.include_router(
        build_ops_router(
            metrics=metrics,
            readiness_checks=readiness_checks,
            readiness_timeout_seconds=settings.observability.readiness_timeout_seconds,
        )
    )
    if services is not None:
        app.state.gateway = services
    if services is not None or inference_routes:
        app.include_router(inference.router)
    app.add_middleware(MetricsMiddleware, metrics=metrics)
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestIdMiddleware)
    return app
