"""Per-key rate limiting (requests per minute). TPM and concurrency quotas arrive in Phase 5."""

import time
from collections.abc import Callable
from typing import Any, Protocol

from neuronix.core.errors import DependencyUnavailableError, RateLimitedError
from neuronix.core.logging import get_logger

_log = get_logger(__name__)
_WINDOW = 60


class RateLimiter(Protocol):
    async def check(self, key_id: str, limit_per_minute: int) -> None:
        """Count one request; raise ``RateLimitedError`` (with Retry-After) when over the limit."""
        ...


def _limited(window_end: float, now: float, limit: int) -> RateLimitedError:
    retry = max(1, int(window_end - now))
    return RateLimitedError(
        f"rate limit of {limit} requests per minute exceeded",
        code="rate_limit_exceeded",
        headers={"Retry-After": str(retry)},
    )


class NoLimiter:
    async def check(self, key_id: str, limit_per_minute: int) -> None:
        return None


class InMemoryRateLimiter:
    """Fixed window per process. Good for tests and single-replica use."""

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self._now = now
        self._counts: dict[tuple[str, int], int] = {}

    async def check(self, key_id: str, limit_per_minute: int) -> None:
        now = self._now()
        window = int(now // _WINDOW)
        self._counts = {k: v for k, v in self._counts.items() if k[1] >= window}
        count = self._counts.get((key_id, window), 0) + 1
        self._counts[(key_id, window)] = count
        if count > limit_per_minute:
            raise _limited((window + 1) * _WINDOW, now, limit_per_minute)


class RedisRateLimiter:
    """Fixed window shared by every gateway replica."""

    def __init__(
        self, redis: Any, *, fail_open: bool = False, now: Callable[[], float] = time.time
    ) -> None:
        self._r = redis
        self._fail_open = fail_open
        self._now = now

    async def check(self, key_id: str, limit_per_minute: int) -> None:
        now = self._now()
        window = int(now // _WINDOW)
        key = f"nx:rl:{key_id}:{window}"
        try:
            pipe = self._r.pipeline(transaction=False)
            pipe.incr(key)
            pipe.expire(key, 2 * _WINDOW)
            count = int((await pipe.execute())[0])
        except Exception as exc:
            if self._fail_open:
                _log.warning("rate_limiter_unavailable_failing_open")
                return
            raise DependencyUnavailableError(
                "the rate limiter is unavailable", headers={"Retry-After": "5"}
            ) from exc
        if count > limit_per_minute:
            raise _limited((window + 1) * _WINDOW, now, limit_per_minute)
