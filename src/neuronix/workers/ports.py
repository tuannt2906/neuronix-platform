"""Ports of the workers module (ADR-0007). Implementations live in ``database`` and ``adapters``."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from types import TracebackType
from typing import Any, Protocol, Self

from neuronix.workers.domain import Job, JobStatus


class JobRepository(Protocol):
    async def enqueue(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        now: datetime,
        max_attempts: int,
        run_after: datetime | None = None,
    ) -> Job: ...

    async def claim(
        self, *, worker_id: str, now: datetime, lease_seconds: float, limit: int
    ) -> list[Job]:
        """Atomically lease up to ``limit`` due jobs (also recovers expired leases)."""
        ...

    async def mark_succeeded(self, job_id: int, *, worker_id: str, now: datetime) -> bool:
        """Return False when the lease was lost (another worker owns the job now)."""
        ...

    async def mark_failed(
        self,
        job_id: int,
        *,
        worker_id: str,
        error: str,
        now: datetime,
        retry_at: datetime,
        force_dead: bool = False,
    ) -> JobStatus | None:
        """Requeue at ``retry_at``, or move to ``dead`` when attempts are exhausted or forced.

        Returns the resulting status, or None when the lease was lost.
        """
        ...


class JobUnitOfWork(Protocol):
    @property
    def jobs(self) -> JobRepository: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...


JobUnitOfWorkFactory = Callable[[], JobUnitOfWork]


class JobHandler(Protocol):
    kind: str

    async def handle(self, job: Job) -> None:
        """Do the work. Must be idempotent: a job can run more than once. Raise to retry."""
        ...


class LeaseLock(Protocol):
    """A lock that at most one holder owns at a time (Postgres advisory lock in production)."""

    async def try_acquire(self) -> bool: ...

    async def still_held(self) -> bool: ...

    async def release(self) -> None: ...


class LeaderElector(Protocol):
    async def run_while_leader(self, fn: Callable[[], Awaitable[None]]) -> None:
        """Run ``fn`` only while holding leadership; cancel it if leadership is lost."""
        ...
