"""Worker process loop: job consumer on every replica, leader duties on exactly one."""

import asyncio
import contextlib

from prometheus_client import CollectorRegistry, Gauge

from neuronix.core.logging import get_logger
from neuronix.workers.job_queue import JobRunner
from neuronix.workers.ports import LeaderElector

_log = get_logger(__name__)


async def run_worker(
    *,
    runner: JobRunner,
    elector: LeaderElector,
    registry: CollectorRegistry,
    stop: asyncio.Event,
) -> None:
    """Run until ``stop`` is set. Jobs are consumed by every replica; the leader-only duties
    (the deployment reconciler, from Phase 3) run on exactly one."""
    is_leader = Gauge(
        "neuronix_worker_is_leader",
        "1 while this replica holds controller leadership",
        registry=registry,
    )

    async def leader_duties() -> None:
        is_leader.set(1)
        try:
            # Phase 3 replaces this idle wait with the deployment reconciler loop.
            await asyncio.Event().wait()
        finally:
            is_leader.set(0)

    tasks = [
        asyncio.create_task(runner.run_forever(stop), name="job-runner"),
        asyncio.create_task(elector.run_while_leader(leader_duties), name="leader"),
    ]
    stop_task = asyncio.create_task(stop.wait(), name="stop")
    try:
        done, _ = await asyncio.wait({*tasks, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done - {stop_task}:
            exc = task.exception()
            if exc is not None:
                raise exc
    finally:
        stop.set()
        for task in (*tasks, stop_task):
            task.cancel()
        for task in (*tasks, stop_task):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        _log.info("worker_stopped")
