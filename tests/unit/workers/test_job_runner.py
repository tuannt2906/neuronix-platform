import asyncio
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import pytest
from prometheus_client import CollectorRegistry
from tests.fakes.jobs import FakeJobRepository, FakeJobUnitOfWork

from neuronix.core.clock import FrozenClock
from neuronix.workers.domain import Job, JobStatus
from neuronix.workers.job_queue import JobMetrics, JobRunner
from neuronix.workers.ports import JobHandler


class Recorder:
    def __init__(self, kind: str = "work", fail: Exception | None = None) -> None:
        self.kind = kind
        self.fail = fail
        self.seen: list[int] = []

    async def handle(self, job: Job) -> None:
        self.seen.append(job.id)
        if self.fail:
            raise self.fail


class Hang:
    kind = "hang"

    async def handle(self, job: Job) -> None:
        await asyncio.sleep(60)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


@pytest.fixture
def repo() -> FakeJobRepository:
    return FakeJobRepository()


def make_runner(
    repo: FakeJobRepository,
    clock: FrozenClock,
    handlers: Mapping[str, JobHandler],
    **kwargs: Any,
) -> JobRunner:
    return JobRunner(
        uow_factory=lambda: FakeJobUnitOfWork(repo),
        handlers=handlers,
        clock=clock,
        worker_id=kwargs.pop("worker_id", "w1"),
        backoff_base_seconds=10,
        backoff_cap_seconds=100,
        **kwargs,
    )


async def test_success_path(repo: FakeJobRepository, clock: FrozenClock) -> None:
    handler = Recorder()
    job = await repo.enqueue("work", {}, now=clock.now(), max_attempts=3)
    assert await make_runner(repo, clock, {"work": handler}).run_once() == 1
    assert handler.seen == [job.id]
    assert repo.jobs[job.id].status is JobStatus.SUCCEEDED


async def test_jobs_in_the_future_are_not_claimed(
    repo: FakeJobRepository, clock: FrozenClock
) -> None:
    await repo.enqueue(
        "work", {}, now=clock.now(), max_attempts=3, run_after=clock.now() + timedelta(minutes=5)
    )
    r = make_runner(repo, clock, {"work": Recorder()})
    assert await r.run_once() == 0
    clock.advance(301)
    assert await r.run_once() == 1


async def test_failure_requeues_with_backoff_then_dead_letters(
    repo: FakeJobRepository, clock: FrozenClock
) -> None:
    handler = Recorder(fail=RuntimeError("nope"))
    job = await repo.enqueue("work", {}, now=clock.now(), max_attempts=3)
    r = make_runner(repo, clock, {"work": handler})

    await r.run_once()  # attempt 1
    j = repo.jobs[job.id]
    assert j.status is JobStatus.QUEUED
    assert j.attempts == 1
    assert j.run_after == clock.now() + timedelta(seconds=10)
    assert j.last_error == "RuntimeError: nope"
    assert await r.run_once() == 0  # still backing off

    clock.advance(10)
    await r.run_once()  # attempt 2 -> backoff 20s
    assert repo.jobs[job.id].run_after == clock.now() + timedelta(seconds=20)

    clock.advance(20)
    await r.run_once()  # attempt 3 = max -> dead
    assert repo.jobs[job.id].status is JobStatus.DEAD
    clock.advance(10_000)
    assert await r.run_once() == 0  # dead jobs are never claimed again
    assert len(handler.seen) == 3


async def test_unknown_kind_dead_letters_immediately(
    repo: FakeJobRepository, clock: FrozenClock
) -> None:
    job = await repo.enqueue("mystery", {}, now=clock.now(), max_attempts=5)
    await make_runner(repo, clock, {}).run_once()
    j = repo.jobs[job.id]
    assert j.status is JobStatus.DEAD
    assert "no handler" in (j.last_error or "")


async def test_handler_timeout_counts_as_failure(
    repo: FakeJobRepository, clock: FrozenClock
) -> None:
    job = await repo.enqueue("hang", {}, now=clock.now(), max_attempts=3)
    r = make_runner(repo, clock, {"hang": Hang()}, lease_seconds=0.05)
    await r.run_once()
    assert repo.jobs[job.id].status is JobStatus.QUEUED
    assert "TimeoutError" in (repo.jobs[job.id].last_error or "")


async def test_expired_lease_is_recovered_by_another_worker(
    repo: FakeJobRepository, clock: FrozenClock
) -> None:
    job = await repo.enqueue("work", {}, now=clock.now(), max_attempts=3)
    crashed = await repo.claim(worker_id="crashed", now=clock.now(), lease_seconds=30, limit=1)
    assert [j.id for j in crashed] == [job.id]

    handler = Recorder()
    r = make_runner(repo, clock, {"work": handler}, worker_id="w2")
    assert await r.run_once() == 0  # lease still valid
    clock.advance(31)
    assert await r.run_once() == 1
    assert repo.jobs[job.id].status is JobStatus.SUCCEEDED
    assert handler.seen == [job.id]


async def test_job_that_keeps_crashing_workers_is_eventually_dead(
    repo: FakeJobRepository, clock: FrozenClock
) -> None:
    job = await repo.enqueue("work", {}, now=clock.now(), max_attempts=2)
    for _ in range(2):  # two workers each claim and "crash" without reporting
        await repo.claim(worker_id="crash", now=clock.now(), lease_seconds=10, limit=1)
        clock.advance(11)
    assert await make_runner(repo, clock, {"work": Recorder()}).run_once() == 0
    assert repo.jobs[job.id].status is JobStatus.DEAD


async def test_completion_after_lease_loss_does_not_overwrite(
    repo: FakeJobRepository, clock: FrozenClock
) -> None:
    job = await repo.enqueue("work", {}, now=clock.now(), max_attempts=3)
    registry = CollectorRegistry()

    class SlowThenStolen:
        kind = "work"

        async def handle(self, j: Job) -> None:
            clock.advance(400)  # the 300s lease expires while "working"
            await repo.claim(worker_id="thief", now=clock.now(), lease_seconds=300, limit=1)

    r = make_runner(repo, clock, {"work": SlowThenStolen()}, metrics=JobMetrics(registry))
    await r.run_once()
    stolen = repo.jobs[job.id]
    assert stolen.locked_by == "thief"
    assert stolen.status is JobStatus.RUNNING
    sample = registry.get_sample_value(
        "neuronix_jobs_processed_total", {"kind": "work", "outcome": "lease_lost"}
    )
    assert sample == 1


async def test_batch_size_limits_claims(repo: FakeJobRepository, clock: FrozenClock) -> None:
    for _ in range(5):
        await repo.enqueue("work", {}, now=clock.now(), max_attempts=3)
    r = make_runner(repo, clock, {"work": Recorder()}, batch_size=2)
    assert await r.run_once() == 2


async def test_run_forever_drains_then_stops(repo: FakeJobRepository, clock: FrozenClock) -> None:
    handler = Recorder()
    for _ in range(3):
        await repo.enqueue("work", {}, now=clock.now(), max_attempts=3)
    r = make_runner(repo, clock, {"work": handler}, poll_interval_seconds=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(r.run_forever(stop))
    for _ in range(200):
        if len(handler.seen) == 3:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert len(handler.seen) == 3


async def test_metrics_count_outcomes(repo: FakeJobRepository, clock: FrozenClock) -> None:
    registry = CollectorRegistry()
    await repo.enqueue("work", {}, now=clock.now(), max_attempts=3)
    await make_runner(repo, clock, {"work": Recorder()}, metrics=JobMetrics(registry)).run_once()
    sample = registry.get_sample_value(
        "neuronix_jobs_processed_total", {"kind": "work", "outcome": "succeeded"}
    )
    assert sample == 1
