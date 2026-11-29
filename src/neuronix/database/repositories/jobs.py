"""SQL implementation of ``workers.ports.JobRepository`` (``SELECT ... FOR UPDATE SKIP LOCKED``).

Statements are single atomic UPDATE/INSERT ... RETURNING calls, so claiming is race-free across
any number of worker replicas without holding long transactions.
"""

import json
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from neuronix.workers.domain import Job, JobStatus

_COLUMNS = (
    "id, kind, payload, status, attempts, max_attempts, run_after, "
    "locked_by, locked_until, last_error"
)

_CLAIM = text(
    f"""
    UPDATE jobs SET
        status = 'running',
        attempts = attempts + 1,
        locked_by = :worker_id,
        locked_until = :locked_until,
        updated_at = :now
    WHERE id IN (
        SELECT id FROM jobs
        WHERE (status = 'queued' AND run_after <= :now)
           OR (status = 'running' AND locked_until < :now AND attempts < max_attempts)
        ORDER BY run_after, id
        LIMIT :limit
        FOR UPDATE SKIP LOCKED
    )
    RETURNING {_COLUMNS}
    """  # noqa: S608 - _COLUMNS is a module constant, not user input
)

# A job whose lease expired after its last allowed attempt (e.g. it keeps crashing the worker)
# must not be claimed forever: dead-letter it.
_REAP = text(
    """
    UPDATE jobs SET status = 'dead', locked_by = NULL, locked_until = NULL,
                    last_error = COALESCE(last_error, 'lease expired after final attempt'),
                    updated_at = :now
    WHERE status = 'running' AND locked_until < :now AND attempts >= max_attempts
    """
)

_ENQUEUE = text(
    f"""
    INSERT INTO jobs (kind, payload, status, attempts, max_attempts, run_after)
    VALUES (:kind, CAST(:payload AS jsonb), 'queued', 0, :max_attempts, :run_after)
    RETURNING {_COLUMNS}
    """  # noqa: S608
)

_SUCCEED = text(
    """
    UPDATE jobs SET status = 'succeeded', locked_by = NULL, locked_until = NULL,
                    last_error = NULL, updated_at = :now
    WHERE id = :id AND status = 'running' AND locked_by = :worker_id
    RETURNING id
    """
)

_FAIL = text(
    """
    UPDATE jobs SET
        status = CASE WHEN :force_dead OR attempts >= max_attempts THEN 'dead' ELSE 'queued' END,
        run_after = CASE WHEN :force_dead OR attempts >= max_attempts
                         THEN run_after ELSE :retry_at END,
        locked_by = NULL,
        locked_until = NULL,
        last_error = :error,
        updated_at = :now
    WHERE id = :id AND status = 'running' AND locked_by = :worker_id
    RETURNING status
    """
)


def _to_job(row: RowMapping) -> Job:
    payload = row["payload"]
    if isinstance(payload, str):  # raw text() results are not JSON-decoded by SQLAlchemy
        payload = json.loads(payload)
    return Job(
        id=row["id"],
        kind=row["kind"],
        payload=dict(payload),
        status=JobStatus(row["status"]),
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        run_after=row["run_after"],
        locked_by=row["locked_by"],
        locked_until=row["locked_until"],
        last_error=row["last_error"],
    )


class SqlJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def enqueue(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        now: datetime,
        max_attempts: int,
        run_after: datetime | None = None,
    ) -> Job:
        result = await self._session.execute(
            _ENQUEUE,
            {
                "kind": kind,
                "payload": json.dumps(payload),
                "max_attempts": max_attempts,
                "run_after": run_after or now,
            },
        )
        return _to_job(result.mappings().one())

    async def claim(
        self, *, worker_id: str, now: datetime, lease_seconds: float, limit: int
    ) -> list[Job]:
        await self._session.execute(_REAP, {"now": now})
        result = await self._session.execute(
            _CLAIM,
            {
                "worker_id": worker_id,
                "now": now,
                "locked_until": now + timedelta(seconds=lease_seconds),
                "limit": limit,
            },
        )
        return [_to_job(row) for row in result.mappings().all()]

    async def mark_succeeded(self, job_id: int, *, worker_id: str, now: datetime) -> bool:
        result = await self._session.execute(
            _SUCCEED, {"id": job_id, "worker_id": worker_id, "now": now}
        )
        return result.first() is not None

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
        result = await self._session.execute(
            _FAIL,
            {
                "id": job_id,
                "worker_id": worker_id,
                "error": error,
                "now": now,
                "retry_at": retry_at,
                "force_dead": force_dead,
            },
        )
        row = result.first()
        return JobStatus(row[0]) if row else None
