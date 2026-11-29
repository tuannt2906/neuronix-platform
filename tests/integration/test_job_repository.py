import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from neuronix.core.clock import FrozenClock
from neuronix.database.engine import create_session_factory
from neuronix.database.repositories.jobs import SqlJobRepository
from neuronix.database.uow import SqlUnitOfWork
from neuronix.workers.domain import Job, JobStatus
from neuronix.workers.job_queue import JobRunner

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(engine)


async def enqueue(sessions: async_sessionmaker[AsyncSession], n: int, **kw: object) -> list[Job]:
    jobs = []
    async with sessions() as s:
        repo = SqlJobRepository(s)
        for i in range(n):
            jobs.append(
                await repo.enqueue("noop", {"i": i}, now=NOW, max_attempts=kw.get("max", 3))  # type: ignore[arg-type]
            )
        await s.commit()
    return jobs


async def row(engine: AsyncEngine, job_id: int) -> dict[str, object]:
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT * FROM jobs WHERE id = :id"), {"id": job_id})
        return dict(result.mappings().one())


async def test_enqueue_claim_succeed(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    [job] = await enqueue(sessions, 1)
    assert job.status is JobStatus.QUEUED
    assert job.payload == {"i": 0}

    async with sessions() as s:
        repo = SqlJobRepository(s)
        [claimed] = await repo.claim(worker_id="w1", now=NOW, lease_seconds=60, limit=5)
        assert claimed.id == job.id
        assert (claimed.status, claimed.attempts, claimed.locked_by) == (
            JobStatus.RUNNING,
            1,
            "w1",
        )
        assert claimed.locked_until == NOW + timedelta(seconds=60)
        assert await repo.mark_succeeded(job.id, worker_id="w1", now=NOW)
        await s.commit()
    assert (await row(engine, job.id))["status"] == "succeeded"


async def test_future_jobs_wait_and_claim_order_is_fifo(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as s:
        repo = SqlJobRepository(s)
        later = await repo.enqueue(
            "noop", {}, now=NOW, max_attempts=3, run_after=NOW + timedelta(hours=1)
        )
        first = await repo.enqueue("noop", {}, now=NOW, max_attempts=3)
        second = await repo.enqueue("noop", {}, now=NOW, max_attempts=3)
        claimed = await repo.claim(worker_id="w", now=NOW, lease_seconds=60, limit=10)
        assert [j.id for j in claimed] == [first.id, second.id]
        assert later.id not in {j.id for j in claimed}
        await s.commit()


async def test_concurrent_claims_never_hand_out_the_same_job(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """SKIP LOCKED: while worker A holds row locks (uncommitted), worker B gets other rows."""
    jobs = await enqueue(sessions, 10)
    async with sessions() as a, sessions() as b:
        got_a = await SqlJobRepository(a).claim(worker_id="A", now=NOW, lease_seconds=60, limit=5)
        got_b = await SqlJobRepository(b).claim(worker_id="B", now=NOW, lease_seconds=60, limit=5)
        ids_a, ids_b = {j.id for j in got_a}, {j.id for j in got_b}
        assert len(ids_a) == 5
        assert len(ids_b) == 5
        assert ids_a.isdisjoint(ids_b)
        assert ids_a | ids_b == {j.id for j in jobs}
        await a.commit()
        await b.commit()


async def test_many_parallel_workers_process_each_job_exactly_once(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await enqueue(sessions, 40)
    handled: list[int] = []

    class Handler:
        kind = "noop"

        async def handle(self, job: Job) -> None:
            handled.append(job.id)
            await asyncio.sleep(0)

    runners = [
        JobRunner(
            uow_factory=lambda: SqlUnitOfWork(sessions),
            handlers={"noop": Handler()},
            clock=FrozenClock(NOW),
            worker_id=f"w{i}",
            batch_size=3,
        )
        for i in range(6)
    ]
    for _ in range(20):  # loop until drained
        counts = await asyncio.gather(*(r.run_once() for r in runners))
        if sum(counts) == 0:
            break
    assert len(handled) == 40
    assert len(set(handled)) == 40


async def test_expired_lease_is_reclaimed_and_stale_worker_cannot_finish(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    [job] = await enqueue(sessions, 1)
    async with sessions() as s:
        await SqlJobRepository(s).claim(worker_id="old", now=NOW, lease_seconds=30, limit=1)
        await s.commit()

    later = NOW + timedelta(seconds=31)
    async with sessions() as s:
        repo = SqlJobRepository(s)
        [again] = await repo.claim(worker_id="new", now=later, lease_seconds=30, limit=1)
        assert (again.id, again.attempts, again.locked_by) == (job.id, 2, "new")
        # The first worker finally reports back: it no longer owns the job.
        assert not await repo.mark_succeeded(job.id, worker_id="old", now=later)
        assert (
            await repo.mark_failed(job.id, worker_id="old", error="x", now=later, retry_at=later)
            is None
        )
        await s.commit()
    assert (await row(engine, job.id))["locked_by"] == "new"


async def test_failure_requeues_then_dead_letters_at_max_attempts(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    [job] = await enqueue(sessions, 1, max=2)
    retry_at = NOW + timedelta(seconds=30)
    for attempt, expected in ((1, JobStatus.QUEUED), (2, JobStatus.DEAD)):
        async with sessions() as s:
            repo = SqlJobRepository(s)
            now = NOW + timedelta(minutes=attempt)
            [claimed] = await repo.claim(worker_id="w", now=now, lease_seconds=30, limit=1)
            assert claimed.attempts == attempt
            status = await repo.mark_failed(
                job.id, worker_id="w", error=f"boom {attempt}", now=now, retry_at=retry_at
            )
            assert status is expected
            await s.commit()
    final = await row(engine, job.id)
    assert final["status"] == "dead"
    assert final["last_error"] == "boom 2"
    async with sessions() as s:
        assert (
            await SqlJobRepository(s).claim(
                worker_id="w", now=NOW + timedelta(days=1), lease_seconds=30, limit=1
            )
            == []
        )


async def test_force_dead_skips_retries(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    [job] = await enqueue(sessions, 1, max=5)
    async with sessions() as s:
        repo = SqlJobRepository(s)
        await repo.claim(worker_id="w", now=NOW, lease_seconds=30, limit=1)
        status = await repo.mark_failed(
            job.id, worker_id="w", error="no handler", now=NOW, retry_at=NOW, force_dead=True
        )
        await s.commit()
    assert status is JobStatus.DEAD
    assert (await row(engine, job.id))["status"] == "dead"


async def test_job_that_expires_on_its_final_attempt_is_dead_lettered(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    [job] = await enqueue(sessions, 1, max=1)
    async with sessions() as s:
        await SqlJobRepository(s).claim(worker_id="crashes", now=NOW, lease_seconds=10, limit=1)
        await s.commit()
    async with sessions() as s:
        claimed = await SqlJobRepository(s).claim(
            worker_id="other", now=NOW + timedelta(seconds=11), lease_seconds=10, limit=1
        )
        await s.commit()
    assert claimed == []
    assert (await row(engine, job.id))["status"] == "dead"


async def test_unit_of_work_rolls_back_without_commit(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    async with SqlUnitOfWork(sessions) as uow:
        await uow.jobs.enqueue("noop", {}, now=NOW, max_attempts=3)
        # no commit
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM jobs"))).scalar_one() == 0

    async with SqlUnitOfWork(sessions) as uow:
        await uow.jobs.enqueue("noop", {}, now=NOW, max_attempts=3)
        await uow.commit()
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM jobs"))).scalar_one() == 1
