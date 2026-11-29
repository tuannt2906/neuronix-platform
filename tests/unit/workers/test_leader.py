import asyncio
import contextlib

from tests.fakes.locks import FakeLock

from neuronix.workers.adapters.pg_leader import lock_key
from neuronix.workers.leader import AlwaysLeader, LockLeaderElector


def elector(lock: FakeLock) -> LockLeaderElector:
    return LockLeaderElector(lock, retry_seconds=0.01, heartbeat_seconds=0.01)


async def test_runs_fn_while_holding_lock_and_releases_after() -> None:
    lock = FakeLock()
    ran: list[bool] = []

    async def work() -> None:
        ran.append(lock.held)

    await elector(lock).run_while_leader(work)
    assert ran == [True]
    assert lock.release_calls == 1
    assert not lock.held


async def test_waits_until_lock_becomes_available() -> None:
    lock = FakeLock(acquirable=[False, False, True])
    ran = asyncio.Event()
    # (see test_lock_errors_do_not_crash_the_elector for exceptions from the lock itself)

    async def work() -> None:
        ran.set()

    await elector(lock).run_while_leader(work)
    assert ran.is_set()
    assert lock.acquire_calls == 3


async def test_leadership_loss_cancels_work_and_reacquires() -> None:
    lock = FakeLock()
    lock.held_checks = [True, False]  # second heartbeat reports the lock is gone
    starts = 0
    cancelled = 0

    async def work() -> None:
        nonlocal starts, cancelled
        starts += 1
        if starts == 2:
            return  # second term finishes normally, ending the loop
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise

    await asyncio.wait_for(elector(lock).run_while_leader(work), timeout=2)
    assert starts == 2
    assert cancelled == 1
    assert lock.release_calls == 2


async def test_failing_work_releases_and_retries_instead_of_crashing() -> None:
    lock = FakeLock()
    attempts = 0

    async def work() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient")

    await asyncio.wait_for(elector(lock).run_while_leader(work), timeout=2)
    assert attempts == 2
    assert lock.release_calls == 2


async def test_cancelling_the_elector_cancels_work_and_releases_lock() -> None:
    lock = FakeLock()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def work() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(elector(lock).run_while_leader(work))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    assert lock.release_calls == 1


async def test_lock_errors_do_not_crash_the_elector() -> None:
    """A database blip while acquiring must be retried, not take the whole worker down."""
    lock = FakeLock(acquirable=[ConnectionError("db down"), OSError("reset"), True])
    ran = asyncio.Event()

    async def work() -> None:
        ran.set()

    await asyncio.wait_for(elector(lock).run_while_leader(work), timeout=2)
    assert ran.is_set()
    assert lock.acquire_calls == 3


async def test_always_leader_just_runs() -> None:
    ran: list[int] = []

    async def work() -> None:
        ran.append(1)

    await AlwaysLeader().run_while_leader(work)
    assert ran == [1]


def test_lock_key_is_stable_distinct_and_int64() -> None:
    assert lock_key("neuronix.controller") == lock_key("neuronix.controller")
    assert lock_key("a") != lock_key("b")
    assert -(2**63) <= lock_key("anything") < 2**63
