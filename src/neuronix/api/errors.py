"""RFC 9457 ``application/problem+json`` error rendering for the management API."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from neuronix.core.errors import PlatformError
from neuronix.core.logging import get_logger
from neuronix.monitoring.middleware import REQUEST_ID_HEADER, REQUEST_ID_SCOPE_KEY
from neuronix.security.service import AccessDenied

PROBLEM_MEDIA_TYPE = "application/problem+json"
_log = get_logger(__name__)

_HTTP_CODES = {
    400: "invalid_request",
    401: "invalid_api_key",
    403: "permission_denied",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "request_too_large",
    429: "rate_limit_exceeded",
}


def problem(
    request: Request,
    *,
    status: int,
    code: str,
    title: str,
    detail: str | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    request_id = request.scope.get(REQUEST_ID_SCOPE_KEY)
    body: dict[str, Any] = {
        "type": f"urn:neuronix:problem:{code}",
        "title": title,
        "status": status,
        "code": code,
        "request_id": request_id,
    }
    if detail:
        body["detail"] = detail
    if extra:
        body.update(extra)
    headers = {REQUEST_ID_HEADER: request_id} if request_id else None
    return JSONResponse(
        jsonable_encoder(body), status_code=status, media_type=PROBLEM_MEDIA_TYPE, headers=headers
    )


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AccessDenied)
    async def access_denied(request: Request, exc: AccessDenied) -> JSONResponse:
        services = getattr(request.app.state, "services", None)
        if services is not None:
            await services.auth.record_denial(exc)  # its own transaction; never raises
        return await platform_error(request, exc)

    @app.exception_handler(PlatformError)
    async def platform_error(request: Request, exc: PlatformError) -> JSONResponse:
        extra = {"details": exc.details} if exc.details else None
        response = problem(
            request,
            status=exc.http_status,
            code=exc.code,
            title=type(exc).__name__,
            detail=exc.message,
            extra=extra,
        )
        response.headers.update(exc.headers)
        if exc.http_status == 401:
            response.headers["WWW-Authenticate"] = "Bearer"
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return problem(
            request,
            status=400,
            code="invalid_request",
            title="Request validation failed",
            extra={"errors": errors},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, "http_error")
        return problem(
            request,
            status=exc.status_code,
            code=code,
            title=str(exc.detail) if exc.detail else "HTTP error",
        )

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        _log.exception("unhandled_exception", path=request.url.path)
        # Never leak internals to the client; the request_id lets operators find the log line.
        return problem(request, status=500, code="internal_error", title="Internal server error")
