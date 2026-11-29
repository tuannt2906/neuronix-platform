import asyncio

from neuronix.core.health import run_readiness


async def ok() -> None:
    return None


async def boom() -> None:
    raise RuntimeError("password=hunter2 host=10.1.2.3")


async def hang() -> None:
    await asyncio.sleep(10)


async def test_all_ok() -> None:
    report = await run_readiness({"a": ok, "b": ok})
    assert report.ready
    assert report.checks == {"a": "ok", "b": "ok"}


async def test_failure_and_timeout_hide_exception_text() -> None:
    report = await run_readiness({"good": ok, "bad": boom, "slow": hang}, timeout_seconds=0.05)
    assert not report.ready
    assert report.checks == {"good": "ok", "bad": "failed", "slow": "timeout"}
    assert "hunter2" not in repr(report)


async def test_no_checks_is_ready() -> None:
    assert (await run_readiness({})).ready
