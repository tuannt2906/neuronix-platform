"""The Redis-backed quotas against a real Redis: shared windows and atomic concurrency leases."""

import asyncio
import os
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis

from neuronix.core.errors import DependencyUnavailableError, RateLimitedError
from neuronix.gateway.limits import CONCURRENCY, RPM, TPM, RedisRateLimiter


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url)
    yield client
    await client.aclose()


def key() -> str:
    return f"it-{os.urandom(4).hex()}"  # tests share one Redis: never share a key


async def test_requests_per_minute_are_shared_through_redis(redis: Redis) -> None:
    now = [6000.0]
    a = RedisRateLimiter(redis, now=lambda: now[0])
    b = RedisRateLimiter(redis, now=lambda: now[0])  # a second gateway replica
    k = key()
    await a.check(k, 2)
    await b.check(k, 2)
    with pytest.raises(RateLimitedError) as exc:
        await a.check(k, 2)
    assert exc.value.code == RPM
    now[0] += 60
    await b.check(k, 2)


async def test_tokens_per_minute_are_added_after_the_fact_and_shared(redis: Redis) -> None:
    now = [7000.0]
    a = RedisRateLimiter(redis, now=lambda: now[0])
    b = RedisRateLimiter(redis, now=lambda: now[0])
    k = key()
    await a.check_tokens(k, 100)
    await a.add_tokens(k, 60)
    await b.add_tokens(k, 60)
    with pytest.raises(RateLimitedError) as exc:
        await a.check_tokens(k, 100)
    assert exc.value.code == TPM
    await a.add_tokens(k, 0)  # no-ops are harmless
    now[0] += 60
    await a.check_tokens(k, 100)


async def test_concurrency_leases_are_atomic_across_replicas(redis: Redis) -> None:
    limiters = [RedisRateLimiter(redis), RedisRateLimiter(redis)]
    k = key()
    results = await asyncio.gather(
        *(limiters[i % 2].acquire(k, 3, 30) for i in range(12)), return_exceptions=True
    )
    granted = [r for r in results if isinstance(r, str)]
    refused = [r for r in results if isinstance(r, RateLimitedError)]
    assert len(granted) == 3  # exactly the limit, however the calls interleave
    assert len(refused) == 9
    assert all(r.code == CONCURRENCY for r in refused)

    await limiters[0].release(k, granted[0])
    assert await limiters[1].acquire(k, 3, 30)  # a freed slot is usable by another replica
    await limiters[0].release(k, "")  # releasing nothing is fine


async def test_a_leaked_lease_expires_on_its_own(redis: Redis) -> None:
    now = [8000.0]
    limiter = RedisRateLimiter(redis, now=lambda: now[0])
    k = key()
    await limiter.acquire(k, 1, 30)
    with pytest.raises(RateLimitedError):
        await limiter.acquire(k, 1, 30)
    now[0] += 31  # the crashed gateway never released it
    assert await limiter.acquire(k, 1, 30)


async def test_redis_being_down_fails_closed_or_open_as_configured() -> None:
    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    closed = RedisRateLimiter(dead)
    with pytest.raises(DependencyUnavailableError):
        await closed.check("k", 1)
    with pytest.raises(DependencyUnavailableError):
        await closed.check_tokens("k", 1)
    with pytest.raises(DependencyUnavailableError):
        await closed.acquire("k", 1, 30)

    open_ = RedisRateLimiter(dead, fail_open=True)
    await open_.check("k", 1)  # serve without the limit rather than refuse everyone
    await open_.check_tokens("k", 1)
    assert await open_.acquire("k", 1, 30) == ""
    await open_.add_tokens("k", 5)  # best effort: never raises
    await open_.release("k", "x")
    await dead.aclose()
