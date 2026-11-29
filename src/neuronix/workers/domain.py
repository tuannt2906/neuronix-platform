"""Pure job-queue domain: the ``Job`` entity, statuses and retry backoff."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEAD = "dead"


@dataclass(frozen=True, slots=True)
class Job:
    id: int
    kind: str
    payload: dict[str, Any]
    status: JobStatus
    attempts: int
    max_attempts: int
    run_after: datetime
    locked_by: str | None = None
    locked_until: datetime | None = None
    last_error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def backoff_seconds(attempts: int, *, base: float, cap: float) -> float:
    """Exponential backoff: ``base * 2**(attempts-1)`` capped at ``cap``. ``attempts`` >= 1."""
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    # Cap the exponent first so huge attempt counts cannot overflow.
    exponent = min(attempts - 1, 62)
    return float(min(base * (2**exponent), cap))
