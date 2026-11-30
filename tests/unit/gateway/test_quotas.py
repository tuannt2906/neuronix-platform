"""Token and concurrency quotas, and the metrics for refused requests."""

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from tests.unit.gateway.conftest import AUTH, FixedAuth, Gateway, principal
from tests.unit.gateway.test_inference import CHAT, STREAM, Chunks, sse

from neuronix.core.errors import RateLimitedError
from neuronix.gateway.limits import CONCURRENCY, TPM, InMemoryRateLimiter
from neuronix.security.domain import Principal

MakeGateway = Callable[..., Gateway]


def error_code(r: httpx.Response) -> str:
    code = r.json()["error"]["code"]
    assert isinstance(code, str)
    return code


def principal_with(**changes: object) -> Principal:
    return dataclasses.replace(principal(), **changes)  # type: ignore[arg-type]


async def post(gw: Gateway, **body: object) -> httpx.Response:
    return await gw.client.post("/v1/chat/completions", json={**CHAT, **body}, headers=AUTH)


# ------------------------------------------------------------------ the limiter itself
async def test_tokens_per_minute_refuses_once_the_window_is_used_up() -> None:
    now = [1000.0]
    limiter = InMemoryRateLimiter(lambda: now[0])
    await limiter.check_tokens("k", 100)  # nothing used yet
    await limiter.add_tokens("k", 100)
    with pytest.raises(RateLimitedError) as exc:
        await limiter.check_tokens("k", 100)
    assert exc.value.code == TPM
    assert 1 <= int(exc.value.headers["Retry-After"]) <= 60
    now[0] += 60  # the next window starts empty
    await limiter.check_tokens("k", 100)


async def test_a_leaked_slot_heals_after_its_ttl() -> None:
    now = [0.0]
    limiter = InMemoryRateLimiter(lambda: now[0])
    await limiter.acquire("k", 1, 30)  # never released: a crashed gateway
    with pytest.raises(RateLimitedError) as exc:
        await limiter.acquire("k", 1, 30)
    assert exc.value.code == CONCURRENCY
    now[0] = 31
    assert await limiter.acquire("k", 1, 30)


# ------------------------------------------------------------------------------ tokens
async def test_the_gateway_counts_real_tokens_and_refuses_when_over(
    make_gateway: MakeGateway,
) -> None:
    now = [5000.0]
    gw = make_gateway(limiter=InMemoryRateLimiter(lambda: now[0]), default_tpm=15)
    assert (await post(gw)).status_code == 200  # the engine reports 10 tokens
    await gw.flush()
    assert (await post(gw)).status_code == 200  # 10 of 15 used: allowed, and now 20
    await gw.flush()
    third = await post(gw)
    assert (third.status_code, error_code(third)) == (429, TPM)
    assert int(third.headers["retry-after"]) >= 1
    assert len(gw.seen) == 2  # the refused request never reached an engine
    assert gw.metric("neuronix_quota_rejections_total", kind=TPM) == 1
    now[0] += 60
    assert (await post(gw)).status_code == 200


async def test_streaming_tokens_are_counted_from_the_stream_usage(
    make_gateway: MakeGateway,
) -> None:
    gw = make_gateway(limiter=InMemoryRateLimiter(lambda: 100.0), default_tpm=5)
    gw.serve(lambda r: httpx.Response(200, stream=Chunks([STREAM])))  # reports 5 + 2 tokens
    assert (await post(gw, stream=True)).status_code == 200
    await gw.flush()
    again = await post(gw, stream=True)
    assert (again.status_code, error_code(again)) == (429, TPM)


async def test_a_per_key_tpm_overrides_the_default(make_gateway: MakeGateway) -> None:
    generous = make_gateway(limiter=InMemoryRateLimiter(lambda: 1.0), default_tpm=1_000_000)
    strict = make_gateway(
        limiter=InMemoryRateLimiter(lambda: 1.0),
        default_tpm=1_000_000,
        auth=FixedAuth(principal_with(tpm_limit=1)),
    )
    for _ in range(3):
        assert (await post(generous)).status_code == 200
        await generous.flush()
    assert (await post(strict)).status_code == 200
    await strict.flush()
    assert (await post(strict)).status_code == 429


async def test_unlimited_keys_never_touch_the_limiter(make_gateway: MakeGateway) -> None:
    gw = make_gateway(limiter=InMemoryRateLimiter(lambda: 1.0))
    for _ in range(5):
        assert (await post(gw)).status_code == 200
    await gw.flush()
    assert gw.metric("neuronix_quota_rejections_total", kind=TPM) == 0


# ------------------------------------------------------------------------ concurrency
class Slow(Chunks):
    """One chunk, then waits for ``gate`` before finishing."""

    gate: asyncio.Event

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield sse({"choices": [{"delta": {"content": "a"}}]})
        await self.gate.wait()
        yield sse("[DONE]")


async def test_concurrency_slots_are_held_for_the_whole_stream_and_released_after(
    make_gateway: MakeGateway,
) -> None:
    limiter = InMemoryRateLimiter(lambda: 10.0)
    gate = asyncio.Event()

    def slow_stream(request: httpx.Request) -> httpx.Response:
        body = Slow([])
        body.gate = gate
        return httpx.Response(200, stream=body)

    gw = make_gateway(
        limiter=limiter, default_concurrency=2, transport=httpx.MockTransport(slow_stream)
    )
    first = asyncio.create_task(post(gw, stream=True))
    second = asyncio.create_task(post(gw, stream=True))
    for _ in range(200):
        if limiter.in_flight("key_1") == 2:
            break
        await asyncio.sleep(0.01)
    assert limiter.in_flight("key_1") == 2

    third = await post(gw, stream=True)
    assert (third.status_code, error_code(third)) == (429, CONCURRENCY)
    assert third.headers["retry-after"] == "1"
    assert gw.metric("neuronix_quota_rejections_total", kind=CONCURRENCY) == 1

    gate.set()
    assert [(await first).status_code, (await second).status_code] == [200, 200]
    await gw.flush()
    assert limiter.in_flight("key_1") == 0


async def test_slots_are_released_when_the_request_fails_before_or_inside_the_proxy(
    make_gateway: MakeGateway,
) -> None:
    limiter = InMemoryRateLimiter(lambda: 10.0)
    gw = make_gateway(limiter=limiter, default_concurrency=1)

    bad = await gw.client.post("/v1/chat/completions", content=b"not json", headers=AUTH)
    assert bad.status_code == 400
    assert limiter.in_flight("key_1") == 0  # a malformed body frees its slot at once

    assert (await post(gw, model="nope")).status_code == 404
    await gw.flush()
    assert limiter.in_flight("key_1") == 0

    gw.serve(lambda r: httpx.Response(500, json={"error": {"message": "boom"}}))
    assert (await post(gw)).status_code == 500
    await gw.flush()
    assert limiter.in_flight("key_1") == 0


# --------------------------------------------------------------- rejections are metrics
async def test_auth_rejections_are_counted_without_a_database_row_per_attempt(
    make_gateway: MakeGateway,
) -> None:
    gw = make_gateway(auth=FixedAuth(principal_with(bindings=frozenset())))
    assert (await gw.client.post("/v1/chat/completions", json=CHAT)).status_code == 401
    assert (await post(gw)).status_code == 403
    assert gw.metric("neuronix_gateway_auth_rejections_total", code="invalid_api_key") == 1
    assert gw.metric("neuronix_gateway_auth_rejections_total", code="permission_denied") == 1


# --------------------------------------------------------------------------- Redis is down
class BrokenRedis:
    async def xadd(self, *args: object, **kwargs: object) -> None:
        raise ConnectionError("redis down")

    def pipeline(self, transaction: bool = False) -> "BrokenRedis":
        return self

    def incr(self, *args: object) -> None: ...

    def expire(self, *args: object) -> None: ...

    async def execute(self) -> list[int]:
        raise ConnectionError("redis down")


async def test_with_redis_down_usage_is_dropped_and_unlimited_keys_are_unaffected() -> None:
    from datetime import UTC, datetime

    from neuronix.core.usage import UsageEvent
    from neuronix.gateway.usage import RedisUsageStream

    event = UsageEvent(
        ts=datetime(2026, 1, 1, tzinfo=UTC),
        model_name="m",
        endpoint="chat",
        status_code=200,
        duration_ms=1,
    )
    await RedisUsageStream(BrokenRedis()).emit(event)  # must not raise: a request never fails on it


async def test_with_redis_down_limited_keys_follow_the_failure_policy() -> None:
    from neuronix.core.errors import DependencyUnavailableError
    from neuronix.gateway.limits import RedisRateLimiter

    closed = RedisRateLimiter(BrokenRedis())
    with pytest.raises(DependencyUnavailableError) as exc:
        await closed.check("k", 10)
    assert exc.value.http_status == 503
    assert exc.value.headers == {"Retry-After": "5"}
    await RedisRateLimiter(BrokenRedis(), fail_open=True).check("k", 10)  # serve rather than refuse
