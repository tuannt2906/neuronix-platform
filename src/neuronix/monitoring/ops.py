"""Operational endpoints shared by the api and gateway roles: /health, /ready, /metrics.

* ``/health``  liveness: the process is up and the event loop answers. No dependency checks.
* ``/ready``   readiness: the dependencies this role needs are reachable.
* ``/metrics`` Prometheus exposition. Unauthenticated; expose it on the cluster network only.
"""

from collections.abc import Mapping

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from neuronix.core.health import ReadinessCheck, run_readiness
from neuronix.monitoring.metrics import METRICS_CONTENT_TYPE, HttpMetrics


def build_ops_router(
    *,
    metrics: HttpMetrics,
    readiness_checks: Mapping[str, ReadinessCheck],
    readiness_timeout_seconds: float,
) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/ready")
    async def ready() -> JSONResponse:
        report = await run_readiness(readiness_checks, timeout_seconds=readiness_timeout_seconds)
        body = {"status": "ready" if report.ready else "not_ready", "checks": report.checks}
        return JSONResponse(body, status_code=200 if report.ready else 503)

    @router.get("/metrics")
    async def prometheus() -> Response:
        return Response(metrics.render(), media_type=METRICS_CONTENT_TYPE)

    return router
