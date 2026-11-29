"""In-memory ``JobRepository`` / ``JobUnitOfWork`` mirroring the SQL semantics."""

from dataclasses import replace
from datetime import datetime, timedelta
from types import TracebackType
from typing import Any, Self

from neuronix.workers.domain import Job, JobStatus


class FakeJobRepository:
    def __init__(self) -> None:
        self.jobs: dict[int, Job] = {}
        self._next_id = 1

    async def enqueue(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        now: datetime,
        max_attempts: int,
        run_after: datetime | None = None,
    ) -> Job:
        job = Job(
            id=self._next_id,
            kind=kind,
            payload=payload,
            status=JobStatus.QUEUED,
            attempts=0,
            max_attempts=max_attempts,
            run_after=run_after or now,
        )
        self.jobs[job.id] = job
        self._next_id += 1
        return job

    async def claim(
        self, *, worker_id: str, now: datetime, lease_seconds: float, limit: int
    ) -> list[Job]:
        for job in list(self.jobs.values()):  # reap exhausted expired leases
            if (
                job.status is JobStatus.RUNNING
                and job.locked_until is not None
                and job.locked_until < now
                and job.attempts >= job.max_attempts
            ):
                self.jobs[job.id] = replace(job, status=JobStatus.DEAD, locked_by=None)
        due = sorted(
            (
                j
                for j in self.jobs.values()
                if (j.status is JobStatus.QUEUED and j.run_after <= now)
                or (
                    j.status is JobStatus.RUNNING
                    and j.locked_until is not None
                    and j.locked_until < now
                    and j.attempts < j.max_attempts
                )
            ),
            key=lambda j: (j.run_after, j.id),
        )[:limit]
        claimed = []
        for job in due:
            updated = replace(
                job,
                status=JobStatus.RUNNING,
                attempts=job.attempts + 1,
                locked_by=worker_id,
                locked_until=now + timedelta(seconds=lease_seconds),
            )
            self.jobs[job.id] = updated
            claimed.append(updated)
        return claimed

    def _owned(self, job_id: int, worker_id: str) -> Job | None:
        job = self.jobs.get(job_id)
        if job and job.status is JobStatus.RUNNING and job.locked_by == worker_id:
            return job
        return None

    async def mark_succeeded(self, job_id: int, *, worker_id: str, now: datetime) -> bool:
        job = self._owned(job_id, worker_id)
        if job is None:
            return False
        self.jobs[job_id] = replace(
            job, status=JobStatus.SUCCEEDED, locked_by=None, locked_until=None, last_error=None
        )
        return True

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
        job = self._owned(job_id, worker_id)
        if job is None:
            return None
        dead = force_dead or job.attempts >= job.max_attempts
        self.jobs[job_id] = replace(
            job,
            status=JobStatus.DEAD if dead else JobStatus.QUEUED,
            run_after=job.run_after if dead else retry_at,
            locked_by=None,
            locked_until=None,
            last_error=error,
        )
        return self.jobs[job_id].status


class FakeJobUnitOfWork:
    def __init__(self, repo: FakeJobRepository) -> None:
        self.jobs = repo
        self.commits = 0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1
