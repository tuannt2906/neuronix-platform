"""Domain error hierarchy.

Every error carries a stable machine-readable ``code`` and the HTTP status that conveys the same
meaning. The status is plain semantics (404 means not found everywhere); the transport layers
(``api``, ``gateway``) decide how to render it (problem+json or the OpenAI error shape).
"""

from collections.abc import Mapping
from typing import Any, ClassVar


class PlatformError(Exception):
    code: str = "internal_error"  # class default; an instance may override it
    http_status: ClassVar[int] = 500
    default_message: ClassVar[str] = "Internal error"

    def __init__(
        self,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
        code: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.message = message or self.default_message
        self.details: dict[str, Any] = dict(details or {})
        self.headers: dict[str, str] = dict(headers or {})  # e.g. Retry-After
        if code is not None:
            self.code = code
        super().__init__(self.message)


class InvalidRequestError(PlatformError):
    code = "invalid_request"
    http_status = 400
    default_message = "Invalid request"


class AuthenticationError(PlatformError):
    code = "invalid_api_key"
    http_status = 401
    default_message = "Missing or invalid credentials"


class PermissionDeniedError(PlatformError):
    code = "permission_denied"
    http_status = 403
    default_message = "Permission denied"


class NotFoundError(PlatformError):
    code = "not_found"
    http_status = 404
    default_message = "Resource not found"


class ConflictError(PlatformError):
    code = "conflict"
    http_status = 409
    default_message = "Conflict with the current state of the resource"


class UnprocessableError(PlatformError):
    """The request is well-formed but cannot be satisfied (bad engine params, no fit...)."""

    code = "unprocessable"
    http_status = 422
    default_message = "The request cannot be processed"


class RequestTooLargeError(PlatformError):
    code = "request_too_large"
    http_status = 413
    default_message = "The request body is too large"


class UpstreamError(PlatformError):
    """The model engine failed or was unreachable (502)."""

    code = "upstream_error"
    http_status = 502
    default_message = "The model endpoint failed to answer"


class UpstreamTimeoutError(PlatformError):
    code = "upstream_timeout"
    http_status = 504
    default_message = "The model endpoint did not answer in time"


class RateLimitedError(PlatformError):
    code = "rate_limit_exceeded"
    http_status = 429
    default_message = "Rate limit exceeded"


class DependencyUnavailableError(PlatformError):
    code = "dependency_unavailable"
    http_status = 503
    default_message = "A required dependency is unavailable"


class ConfigurationError(PlatformError):
    code = "configuration_error"
    http_status = 500
    default_message = "Invalid configuration"
