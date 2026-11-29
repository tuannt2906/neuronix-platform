"""Job consumer: claim, dispatch to handlers, retry with backoff, dead-letter (ADR-0007)."""

import asyncio
from collections.abc import Mapping
from datetime import timedelta
from typing import Final

from prometheus_client import CollectorRegistry, Counter

from neuronix.core.clock import Clock
from neuronix.core.logging import get_logger
from neuronix.workers.domain import Job, JobStatus, backoff_seconds
from neuronix.workers.ports import JobHandler, JobUnitOfWorkFactory

_log = get_logger(__name__)
_MAX_ERROR_LENGTH: Final = 2000


class JobMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.processed = Counter(
            "neuronix_jobs_processed_total",
            "Jobs processed by outcome",
            ["kind", "outcome"],
            registry=registry,
        )


class JobRunner:
    def __init__(
        self,
        *,
        uow_factory: JobUnitOfWorkFactory,
        handlers: Mapping[str, JobHandler],
        clock: Clock,
        worker_id: str,
        batch_size: int = 10,
        lease_seconds: float = 300.0,
        backoff_base_seconds: float = 5.0,
        backoff_cap_seconds: float = 300.0,
        poll_interval_seconds: float = 1.0,
        metrics: JobMetrics | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._handlers = handlers
        self._clock = clock
        self._worker_id = worker_id
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds
        self._backoff_base = backoff_base_seconds
        self._backoff_cap = backoff_cap_seconds
        self._poll_interval = poll_interval_seconds
        self._metrics = metrics

    async def run_once(self) -> int:
        """Claim and process one batch. Returns the number of jobs claimed."""
        async with self._uow_factory() as uow:
            jobs = await uow.jobs.claim(
                worker_id=self._worker_id,
                now=self._clock.now(),
                lease_seconds=self._lease_seconds,
                limit=self._batch_size,
            )
            await uow.commit()
        for job in jobs:
            await self._process(job)
        return len(jobs)

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                claimed = await self.run_once()
            except Exception:
                _log.exception("job_runner_iteration_failed")
                claimed = 0
            if claimed == 0:
                try:
                    async with asyncio.timeout(self._poll_interval):
                        await stop.wait()
                except TimeoutError:
                    pass

    async def _process(self, job: Job) -> None:
        handler = self._handlers.get(job.kind)
        if handler is None:
            # No retry can fix a missing handler: dead-letter immediately.
            await self._fail(job, f"no handler registered for kind {job.kind!r}", force_dead=True)
            return
        try:
            async with asyncio.timeout(self._lease_seconds):
                await handler.handle(job)
        except Exception as exc:
            _log.warning("job_failed", job_id=job.id, kind=job.kind, attempt=job.attempts)
            await self._fail(job, f"{type(exc).__name__}: {exc}")
            return
        async with self._uow_factory() as uow:
            owned = await uow.jobs.mark_succeeded(
                job.id, worker_id=self._worker_id, now=self._clock.now()
            )
            await uow.commit()
        self._count(job, "succeeded" if owned else "lease_lost")

    async def _fail(self, job: Job, error: str, *, force_dead: bool = False) -> None:
        now = self._clock.now()
        delay = backoff_seconds(
            max(job.attempts, 1), base=self._backoff_base, cap=self._backoff_cap
        )
        async with self._uow_factory() as uow:
            status = await uow.jobs.mark_failed(
                job.id,
                worker_id=self._worker_id,
                error=error[:_MAX_ERROR_LENGTH],
                now=now,
                retry_at=now + timedelta(seconds=delay),
                force_dead=force_dead,
            )
            await uow.commit()
        outcome = "lease_lost" if status is None else status.value
        if status is JobStatus.DEAD:
            _log.error("job_dead_lettered", job_id=job.id, kind=job.kind, error=error)
        self._count(job, outcome)

    def _count(self, job: Job, outcome: str) -> None:
        if self._metrics:
            self._metrics.processed.labels(job.kind, outcome).inc()
