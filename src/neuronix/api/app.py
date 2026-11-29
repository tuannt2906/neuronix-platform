"""Management API application factory."""

from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager

from fastapi import FastAPI

from neuronix import __version__
from neuronix.api.errors import register_error_handlers
from neuronix.config.settings import Settings
from neuronix.core.health import ReadinessCheck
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
) -> FastAPI:
    metrics = metrics or HttpMetrics("api")
    docs = settings.api.docs_enabled
    app = FastAPI(
        title="Neuronix Management API",
        version=__version__,
        openapi_url="/api/v1/openapi.json" if docs else None,
        docs_url="/api/v1/docs" if docs else None,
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
    # Added last = outermost: request id is bound before metrics and routing run.
    app.add_middleware(MetricsMiddleware, metrics=metrics)
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestIdMiddleware)
    return app
