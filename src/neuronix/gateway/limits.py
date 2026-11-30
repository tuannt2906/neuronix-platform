"""Per-key quotas: requests per minute, tokens per minute and concurrent requests.

* **RPM** counts a request when it arrives (fixed one-minute window).
* **TPM** cannot be known before the response: a request is refused when the key has *already*
  used its tokens in the current window, and the real tokens are added when the request ends. A
  single large request can therefore overshoot once; the next one is refused.
* **Concurrency** is held as a lease with a TTL, so a slot leaked by a crashed gateway (or a
  streaming response whose body never started) heals itself.

All three are shared by every gateway replica through Redis.
"""

import time
import uuid
from collections.abc import Callable
from typing import Any, Protocol

from neuronix.core.errors import DependencyUnavailableError, RateLimitedError
from neuronix.core.logging import get_logger

_log = get_logger(__name__)
_WINDOW = 60

RPM = "rate_limit_exceeded"
TPM = "tokens_per_minute_exceeded"
CONCURRENCY = "concurrency_limit_exceeded"


class RateLimiter(Protocol):
    async def check(self, key_id: str, limit_per_minute: int) -> None:
        """Count one request; raise ``RateLimitedError`` (with Retry-After) when over the limit."""
        ...

    async def check_tokens(self, key_id: str, limit_per_minute: int) -> None:
        """Refuse when the key has already used its tokens in the current minute."""
        ...

    async def add_tokens(self, key_id: str, tokens: int) -> None: ...

    async def acquire(self, key_id: str, limit: int, ttl_seconds: float) -> str:
        """Take a concurrency slot (returns its token) or raise ``RateLimitedError``."""
        ...

    async def release(self, key_id: str, slot: str) -> None: ...


def _limited(window_end: float, now: float, limit: int) -> RateLimitedError:
    retry = max(1, int(window_end - now))
    return RateLimitedError(
        f"rate limit of {limit} requests per minute exceeded",
        code=RPM,
        headers={"Retry-After": str(retry)},
    )


def _tokens_limited(window_end: float, now: float, limit: int) -> RateLimitedError:
    retry = max(1, int(window_end - now))
    return RateLimitedError(
        f"token limit of {limit} tokens per minute exceeded",
        code=TPM,
        headers={"Retry-After": str(retry)},
    )


def _concurrency_limited(limit: int) -> RateLimitedError:
    return RateLimitedError(
        f"concurrency limit of {limit} simultaneous requests reached",
        code=CONCURRENCY,
        headers={"Retry-After": "1"},
    )


class NoLimiter:
    async def check(self, key_id: str, limit_per_minute: int) -> None:
        return None

    async def check_tokens(self, key_id: str, limit_per_minute: int) -> None:
        return None

    async def add_tokens(self, key_id: str, tokens: int) -> None:
        return None

    async def acquire(self, key_id: str, limit: int, ttl_seconds: float) -> str:
        return ""

    async def release(self, key_id: str, slot: str) -> None:
        return None


class InMemoryRateLimiter:
    """Fixed windows and leases per process. Good for tests and single-replica use."""

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self._now = now
        self._counts: dict[tuple[str, int], int] = {}
        self._tokens: dict[tuple[str, int], int] = {}
        self._slots: dict[str, dict[str, float]] = {}

    async def check(self, key_id: str, limit_per_minute: int) -> None:
        now = self._now()
        window = int(now // _WINDOW)
        self._counts = {k: v for k, v in self._counts.items() if k[1] >= window}
        count = self._counts.get((key_id, window), 0) + 1
        self._counts[(key_id, window)] = count
        if count > limit_per_minute:
            raise _limited((window + 1) * _WINDOW, now, limit_per_minute)

    async def check_tokens(self, key_id: str, limit_per_minute: int) -> None:
        now = self._now()
        window = int(now // _WINDOW)
        if self._tokens.get((key_id, window), 0) >= limit_per_minute:
            raise _tokens_limited((window + 1) * _WINDOW, now, limit_per_minute)

    async def add_tokens(self, key_id: str, tokens: int) -> None:
        window = int(self._now() // _WINDOW)
        self._tokens = {k: v for k, v in self._tokens.items() if k[1] >= window}
        self._tokens[(key_id, window)] = self._tokens.get((key_id, window), 0) + tokens

    async def acquire(self, key_id: str, limit: int, ttl_seconds: float) -> str:
        now = self._now()
        held = {s: exp for s, exp in self._slots.get(key_id, {}).items() if exp > now}
        if len(held) >= limit:
            self._slots[key_id] = held
            raise _concurrency_limited(limit)
        slot = uuid.uuid4().hex
        held[slot] = now + ttl_seconds
        self._slots[key_id] = held
        return slot

    async def release(self, key_id: str, slot: str) -> None:
        self._slots.get(key_id, {}).pop(slot, None)

    def in_flight(self, key_id: str) -> int:
        now = self._now()
        return sum(1 for exp in self._slots.get(key_id, {}).values() if exp > now)


_ACQUIRE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then return 0 end
redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
redis.call('EXPIRE', KEYS[1], ARGV[5])
return 1
"""


class RedisRateLimiter:
    """Shared by every gateway replica."""

    def __init__(
        self, redis: Any, *, fail_open: bool = False, now: Callable[[], float] = time.time
    ) -> None:
        self._r = redis
        self._fail_open = fail_open
        self._now = now

    def _unavailable(self, exc: Exception) -> DependencyUnavailableError:
        return DependencyUnavailableError(
            "the rate limiter is unavailable", headers={"Retry-After": "5"}
        )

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
            raise self._unavailable(exc) from exc
        if count > limit_per_minute:
            raise _limited((window + 1) * _WINDOW, now, limit_per_minute)

    async def check_tokens(self, key_id: str, limit_per_minute: int) -> None:
        now = self._now()
        window = int(now // _WINDOW)
        try:
            used = int(await self._r.get(f"nx:tpm:{key_id}:{window}") or 0)
        except Exception as exc:
            if self._fail_open:
                return
            raise self._unavailable(exc) from exc
        if used >= limit_per_minute:
            raise _tokens_limited((window + 1) * _WINDOW, now, limit_per_minute)

    async def add_tokens(self, key_id: str, tokens: int) -> None:
        if tokens <= 0:
            return
        key = f"nx:tpm:{key_id}:{int(self._now() // _WINDOW)}"
        try:
            pipe = self._r.pipeline(transaction=False)
            pipe.incrby(key, tokens)
            pipe.expire(key, 2 * _WINDOW)
            await pipe.execute()
        except Exception:
            _log.warning("token_usage_not_recorded")  # the response was already served

    async def acquire(self, key_id: str, limit: int, ttl_seconds: float) -> str:
        now = self._now()
        slot = uuid.uuid4().hex
        try:
            granted = await self._r.eval(
                _ACQUIRE,
                1,
                f"nx:conc:{key_id}",
                now,
                limit,
                now + ttl_seconds,
                slot,
                int(ttl_seconds) + _WINDOW,
            )
        except Exception as exc:
            if self._fail_open:
                _log.warning("concurrency_limiter_unavailable_failing_open")
                return ""
            raise self._unavailable(exc) from exc
        if not granted:
            raise _concurrency_limited(limit)
        return slot

    async def release(self, key_id: str, slot: str) -> None:
        if not slot:
            return
        try:
            await self._r.zrem(f"nx:conc:{key_id}", slot)
        except Exception:
            _log.warning("concurrency_slot_not_released")  # the lease expires on its own
