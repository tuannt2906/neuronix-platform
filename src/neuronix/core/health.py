"""Readiness checks shared by every process role (api, gateway, worker)."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

ReadinessCheck = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    ready: bool
    checks: dict[str, str] = field(default_factory=dict)  # name -> "ok" | "failed" | "timeout"


async def run_readiness(
    checks: Mapping[str, ReadinessCheck], *, timeout_seconds: float = 2.0
) -> ReadinessReport:
    """Run all checks concurrently. A check passes when it returns without raising.

    Failure reasons are deliberately reduced to a short status: exception text can leak
    hostnames or credentials and ``/ready`` is unauthenticated.
    """

    async def one(check: ReadinessCheck) -> str:
        try:
            async with asyncio.timeout(timeout_seconds):
                await check()
        except TimeoutError:
            return "timeout"
        except Exception:
            return "failed"
        return "ok"

    names = list(checks)
    results = await asyncio.gather(*(one(checks[name]) for name in names))
    statuses = dict(zip(names, results, strict=True))
    return ReadinessReport(ready=all(s == "ok" for s in results), checks=statuses)
