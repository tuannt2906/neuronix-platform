"""Leader election logic, independent of the lock technology (ADR-0007).

``LockLeaderElector`` runs a unit of work only while it holds a ``LeaseLock``. The production
lock is a Postgres advisory lock (``workers.adapters.pg_leader``); tests use an in-memory lock.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

from neuronix.core.logging import get_logger
from neuronix.workers.ports import LeaseLock

_log = get_logger(__name__)


class AlwaysLeader:
    """No election: always the leader. For single-process development and tests."""

    async def run_while_leader(self, fn: Callable[[], Awaitable[None]]) -> None:
        await fn()


class LockLeaderElector:
    def __init__(
        self,
        lock: LeaseLock,
        *,
        retry_seconds: float = 5.0,
        heartbeat_seconds: float = 5.0,
    ) -> None:
        self._lock = lock
        self._retry = retry_seconds
        self._heartbeat = heartbeat_seconds

    async def run_while_leader(self, fn: Callable[[], Awaitable[None]]) -> None:
        """Loop forever: acquire, lead, and on loss or failure release and try again.

        Returns only if ``fn`` returns normally. Cancelling this coroutine cancels ``fn`` and
        releases the lock before re-raising.
        """
        while True:
            try:
                acquired = await self._lock.try_acquire()
            except Exception as exc:  # e.g. the database is briefly unreachable
                _log.warning("leader_lock_unavailable", error=type(exc).__name__)
                acquired = False
            if not acquired:
                await asyncio.sleep(self._retry)
                continue
            _log.info("leadership_acquired")
            task = asyncio.ensure_future(fn())
            try:
                finished = await self._lead(task)
            finally:
                await self._stop(task)
                with contextlib.suppress(Exception):
                    await asyncio.shield(self._lock.release())
                _log.info("leadership_released")
            if finished:
                return
            await asyncio.sleep(self._retry)

    async def _lead(self, task: "asyncio.Future[None]") -> bool:
        """Wait for ``task`` while heartbeating. True if it returned normally."""
        while True:
            done, _ = await asyncio.wait({task}, timeout=self._heartbeat)
            if done:
                exc = task.exception()
                if exc is not None:
                    _log.error("leader_task_failed", error=repr(exc))
                    return False
                return True
            if not await self._lock.still_held():
                _log.warning("leadership_lost")
                return False

    @staticmethod
    async def _stop(task: "asyncio.Future[None]") -> None:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
