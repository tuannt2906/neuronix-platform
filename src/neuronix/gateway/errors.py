"""OpenAI-compatible error rendering: ``{"error": {"message", "type", "code", "param"}}``."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from neuronix.core.errors import PlatformError
from neuronix.core.logging import get_logger
from neuronix.monitoring.middleware import REQUEST_ID_HEADER, REQUEST_ID_SCOPE_KEY

_log = get_logger(__name__)


def _openai_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


def openai_error(
    request: Request,
    *,
    status: int,
    message: str,
    code: str | None,
    param: str | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "error": {"message": message, "type": _openai_type(status), "code": code, "param": param}
    }
    request_id = request.scope.get(REQUEST_ID_SCOPE_KEY)
    headers = {REQUEST_ID_HEADER: request_id} if request_id else None
    return JSONResponse(body, status_code=status, headers=headers)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(PlatformError)
    async def platform_error(request: Request, exc: PlatformError) -> JSONResponse:
        services = getattr(request.app.state, "gateway", None)
        metrics = getattr(services, "metrics", None)
        if metrics is not None and exc.code in ("invalid_api_key", "permission_denied"):
            # a metric, not a database row: the volume of rejections is attacker-controlled
            metrics.auth_rejections.labels(exc.code).inc()
        response = openai_error(request, status=exc.http_status, message=exc.message, code=exc.code)
        response.headers.update(exc.headers)
        if exc.http_status == 401:
            response.headers["WWW-Authenticate"] = "Bearer"
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
        message = first.get("msg", "Invalid request")
        return openai_error(
            request, status=400, message=message, code="invalid_request", param=loc or None
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return openai_error(
            request,
            status=exc.status_code,
            message=str(exc.detail) if exc.detail else "HTTP error",
            code=None,
        )

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        _log.exception("unhandled_exception", path=request.url.path)
        return openai_error(
            request, status=500, message="Internal server error", code="internal_error"
        )
