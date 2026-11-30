"""Usage summaries for the management API (``/api/v1/usage`` and ``/api/v1/metrics``)."""

from collections.abc import Callable
from datetime import datetime, timedelta
from types import TracebackType
from typing import Any, Protocol, Self

from neuronix.core.clock import Clock
from neuronix.core.errors import InvalidRequestError
from neuronix.security.domain import Action, Principal
from neuronix.security.service import Authorizer

GROUPS = ("model", "key", "day")


class UsageReader(Protocol):
    async def summary(
        self, project_id: str | None, since: datetime, until: datetime, group_by: str
    ) -> list[dict[str, Any]]: ...


class UsageReadUnitOfWork(Protocol):
    @property
    def usage(self) -> UsageReader: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...


class UsageService:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], UsageReadUnitOfWork],
        clock: Clock,
        authorizer: Authorizer | None = None,
    ) -> None:
        self._uow = uow_factory
        self._clock = clock
        self._authz = authorizer or Authorizer()

    async def summary(
        self,
        actor: Principal,
        *,
        group_by: str = "model",
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if group_by not in GROUPS:
            raise InvalidRequestError(f"group_by must be one of {', '.join(GROUPS)}")
        self._authz.require(actor, Action.USAGE_READ, actor.project_id)
        end = until or self._clock.now()
        start = since or end - timedelta(days=1)
        if start >= end:
            raise InvalidRequestError("'since' must be before 'until'")
        project = None if actor.is_platform_admin else actor.project_id
        async with self._uow() as uow:
            return await uow.usage.summary(project, start, end, group_by)

    async def metrics_summary(
        self, actor: Principal, *, window_minutes: int = 60
    ) -> list[dict[str, Any]]:
        """Requests, tokens and error rate per model over a recent window."""
        end = self._clock.now()
        rows = await self.summary(
            actor, group_by="model", since=end - timedelta(minutes=window_minutes), until=end
        )
        return [
            {
                **r,
                "error_rate": (r["errors"] / r["requests"]) if r["requests"] else 0.0,
                "window_minutes": window_minutes,
            }
            for r in rows
        ]
