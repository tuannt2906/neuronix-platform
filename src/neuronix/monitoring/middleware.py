"""Pure-ASGI middleware (not ``BaseHTTPMiddleware``) so streaming responses are never buffered."""

import re
import time

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from neuronix.core.context import request_context
from neuronix.core.ids import new_request_id
from neuronix.core.logging import get_logger
from neuronix.monitoring.metrics import HttpMetrics

REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID_SCOPE_KEY = "neuronix.request_id"
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_QUIET_PATHS = frozenset({"/health", "/ready", "/metrics"})  # probes and scrapes: debug level
_log = get_logger("neuronix.http")


class AccessLogMiddleware:
    """One structured log line per request (``request_id`` comes from the bound context).

    Replaces uvicorn's access log, which cannot carry the request id. Probe and scrape paths are
    logged at debug level so they do not drown real traffic.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        status = 500
        started = time.perf_counter()

        async def send_capturing(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_capturing)
        finally:
            path = scope["path"]
            log = _log.debug if path in _QUIET_PATHS else _log.info
            log(
                "http_request",
                method=scope["method"],
                path=path,
                route=getattr(scope.get("route"), "path", None),
                status=status,
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
            )


class RequestIdMiddleware:
    """Accept a client-supplied ``X-Request-ID`` (if sane) or generate one; echo it back."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        supplied = Headers(scope=scope).get(REQUEST_ID_HEADER)
        request_id = supplied if supplied and _SAFE_REQUEST_ID.match(supplied) else new_request_id()
        scope[REQUEST_ID_SCOPE_KEY] = request_id

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        with request_context(request_id):
            await self.app(scope, receive, send_with_id)


class MetricsMiddleware:
    """Record request count, latency and in-flight gauge, labelled by route *template*."""

    def __init__(self, app: ASGIApp, metrics: HttpMetrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        status = 500
        started = time.perf_counter()
        self.metrics.inflight.labels(service=self.metrics.service).inc()

        async def send_capturing(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_capturing)
        finally:
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            method = scope["method"]
            service = self.metrics.service
            self.metrics.inflight.labels(service=service).dec()
            self.metrics.requests.labels(service, method, route, str(status)).inc()
            self.metrics.duration.labels(service, method, route).observe(
                time.perf_counter() - started
            )
