import asyncio
import contextlib

from prometheus_client import CollectorRegistry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from neuronix.core.clock import SystemClock
from neuronix.database.engine import create_session_factory
from neuronix.database.uow import SqlUnitOfWork
from neuronix.workers.adapters.pg_leader import PgAdvisoryLock
from neuronix.workers.handlers import default_handlers
from neuronix.workers.job_queue import JobMetrics, JobRunner
from neuronix.workers.leader import LockLeaderElector
from neuronix.workers.main import run_worker


async def test_advisory_lock_is_exclusive_and_released_on_release(engine: AsyncEngine) -> None:
    a, b = PgAdvisoryLock(engine, "lock-x"), PgAdvisoryLock(engine, "lock-x")
    assert await a.try_acquire()
    assert await a.try_acquire()  # re-entrant for the holder: no second connection
    assert not await b.try_acquire()
    assert await a.still_held()

    await a.release()
    assert not await a.still_held()
    assert await b.try_acquire()
    await b.release()


async def test_different_lock_names_do_not_conflict(engine: AsyncEngine) -> None:
    a, b = PgAdvisoryLock(engine, "one"), PgAdvisoryLock(engine, "two")
    assert await a.try_acquire()
    assert await b.try_acquire()
    await a.release()
    await b.release()


async def test_lock_is_lost_when_the_connection_is_killed_and_can_be_taken_over(
    engine: AsyncEngine,
) -> None:
    holder, challenger = PgAdvisoryLock(engine, "failover"), PgAdvisoryLock(engine, "failover")
    assert await holder.try_acquire()
    async with engine.connect() as admin:  # kill every other session that holds our advisory lock
        await admin.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid <> pg_backend_pid()"
            )
        )
    assert not await holder.still_held()  # heartbeat notices
    assert await challenger.try_acquire()  # Postgres freed the lock: failover works
    await challenger.release()


async def test_only_one_elector_leads_and_follower_takes_over(engine: AsyncEngine) -> None:
    active: set[str] = set()
    overlap = False
    started: dict[str, asyncio.Event] = {"a": asyncio.Event(), "b": asyncio.Event()}

    def make(name: str) -> asyncio.Task[None]:
        async def work() -> None:
            nonlocal overlap
            active.add(name)
            overlap = overlap or len(active) > 1
            started[name].set()
            try:
                await asyncio.Event().wait()
            finally:
                active.discard(name)

        elector = LockLeaderElector(
            PgAdvisoryLock(engine, "elect"), retry_seconds=0.05, heartbeat_seconds=0.05
        )
        return asyncio.create_task(elector.run_while_leader(work))

    task_a = make("a")
    await asyncio.wait_for(started["a"].wait(), timeout=5)
    task_b = make("b")
    await asyncio.sleep(0.4)
    assert active == {"a"}
    assert not started["b"].is_set()

    task_a.cancel()  # leader shuts down: releases the lock
    with contextlib.suppress(asyncio.CancelledError):
        await task_a
    await asyncio.wait_for(started["b"].wait(), timeout=5)
    assert active == {"b"}
    assert not overlap

    task_b.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task_b


async def test_worker_process_loop_consumes_jobs_and_reports_leadership(
    engine: AsyncEngine,
) -> None:
    sessions = create_session_factory(engine)
    registry = CollectorRegistry()
    async with SqlUnitOfWork(sessions) as uow:
        clock = SystemClock()
        for _ in range(3):
            await uow.jobs.enqueue("noop", {}, now=clock.now(), max_attempts=3)
        await uow.jobs.enqueue("not-a-registered-kind", {}, now=clock.now(), max_attempts=3)
        await uow.commit()

    runner = JobRunner(
        uow_factory=lambda: SqlUnitOfWork(sessions),
        handlers=default_handlers(),
        clock=SystemClock(),
        worker_id="it-worker",
        poll_interval_seconds=0.05,
        metrics=JobMetrics(registry),
    )
    elector = LockLeaderElector(
        PgAdvisoryLock(engine, "worker-loop"), retry_seconds=0.05, heartbeat_seconds=0.05
    )
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_worker(runner=runner, elector=elector, registry=registry, stop=stop)
    )

    async def statuses() -> dict[str, int]:
        async with engine.connect() as conn:
            rows = await conn.execute(text("SELECT status, count(*) FROM jobs GROUP BY status"))
            return {r[0]: r[1] for r in rows}

    for _ in range(100):
        if await statuses() == {"succeeded": 3, "dead": 1}:
            break
        await asyncio.sleep(0.05)
    assert await statuses() == {"succeeded": 3, "dead": 1}
    assert registry.get_sample_value("neuronix_worker_is_leader") == 1

    stop.set()
    await asyncio.wait_for(task, timeout=5)  # graceful shutdown
    assert registry.get_sample_value("neuronix_worker_is_leader") == 0
