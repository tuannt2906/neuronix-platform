"""Per-request context carried through contextvars and merged into every log line."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import structlog


@dataclass(frozen=True, slots=True)
class RequestContext:
    request_id: str
    principal_id: str | None = None


_current: ContextVar[RequestContext | None] = ContextVar("neuronix_request_context", default=None)


def current_context() -> RequestContext | None:
    return _current.get()


def current_request_id() -> str | None:
    ctx = _current.get()
    return ctx.request_id if ctx else None


@contextmanager
def request_context(request_id: str, principal_id: str | None = None) -> Iterator[RequestContext]:
    """Bind a request context for the duration of the ``with`` block (also binds log fields)."""
    ctx = RequestContext(request_id=request_id, principal_id=principal_id)
    token = _current.set(ctx)
    structlog.contextvars.bind_contextvars(request_id=request_id)
    if principal_id:
        structlog.contextvars.bind_contextvars(principal_id=principal_id)
    try:
        yield ctx
    finally:
        structlog.contextvars.unbind_contextvars("request_id", "principal_id")
        _current.reset(token)
