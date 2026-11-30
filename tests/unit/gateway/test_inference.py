"""The inference path: auth, limits, routing, streaming, retries, timeouts, usage accounting."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from tests.unit.gateway.conftest import (
    AUTH,
    FixedAuth,
    Gateway,
    chat_ok,
    principal,
    route_for,
)

from neuronix.core.clock import FrozenClock
from neuronix.core.errors import AuthenticationError, DependencyUnavailableError
from neuronix.gateway.auth import CachedAuthenticator
from neuronix.gateway.limits import InMemoryRateLimiter, RedisRateLimiter
from neuronix.gateway.proxy import CANCELLED, ProxyConfig
from neuronix.router.router import CircuitBreaker
from neuronix.security.domain import Role

MakeGateway = Callable[..., Gateway]
CHAT = {"model": "chat", "messages": [{"role": "user", "content": "hello"}]}


def sse(*events: dict | str) -> bytes:  # type: ignore[type-arg]
    lines = [f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events]
    return "".join(lines).encode()


STREAM = sse(
    {"choices": [{"delta": {"content": "a"}}]},
    {"choices": [{"delta": {"content": "b"}}]},
    {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
    "[DONE]",
)


def stream_ok(request: httpx.Request) -> httpx.Response:
    # a real transport hands over an unread body; ``content=`` would pre-load it
    return httpx.Response(
        200, stream=Chunks([STREAM]), headers={"content-type": "text/event-stream"}
    )


class Chunks(httpx.AsyncByteStream):
    """A response body that yields ``chunks`` then optionally fails or stalls."""

    def __init__(
        self, chunks: list[bytes], *, then: Exception | None = None, stall: bool = False
    ) -> None:
        self.chunks, self.then, self.stall = chunks, then, stall
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for c in self.chunks:
            yield c
        if self.then:
            raise self.then
        if self.stall:
            await asyncio.sleep(30)

    async def aclose(self) -> None:
        self.closed = True


# ------------------------------------------------------------------------ happy paths
async def test_non_streaming_chat_rewrites_model_and_records_usage(
    make_gateway: MakeGateway,
) -> None:
    gw = make_gateway(route_for("chat", "http://up0"))
    r = await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    assert r.status_code == 200
    [sent] = gw.seen
    assert str(sent.url) == "http://up0/v1/chat/completions"
    assert json.loads(sent.content)["model"] == "served-chat"  # the engine's name, not the alias
    assert "authorization" not in sent.headers  # client credentials never reach the engine
    assert sent.headers["x-request-id"]

    await gw.flush()
    [event] = gw.sink.events
    assert (event.status_code, event.endpoint, event.model_name) == (200, "chat", "chat")
    assert (event.prompt_tokens, event.completion_tokens) == (7, 3)
    assert event.project_id == "prj_1"
    assert event.api_key_id == "key_1"
    assert event.deployment_id == "dep_1"
    assert gw.metric("neuronix_requests_total", model="chat", endpoint="chat", status="200") == 1
    assert gw.metric("neuronix_tokens_total", model="chat", direction="completion") == 3


async def test_other_endpoints_use_their_own_paths(make_gateway: MakeGateway) -> None:
    gw = make_gateway(route_for("chat", "http://up0"))
    await gw.client.post("/v1/completions", json={"model": "chat", "prompt": "x"}, headers=AUTH)
    await gw.client.post("/v1/embeddings", json={"model": "chat", "input": "x"}, headers=AUTH)
    assert [r.url.path for r in gw.seen] == ["/v1/completions", "/v1/embeddings"]
    await gw.flush()
    assert [e.endpoint for e in gw.sink.events] == ["completion", "embedding"]


async def test_streaming_is_relayed_and_usage_is_injected_and_parsed(
    make_gateway: MakeGateway,
) -> None:
    gw = make_gateway()
    gw.serve(stream_ok)
    r = await gw.client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers=AUTH)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.content == STREAM  # byte for byte
    assert json.loads(gw.seen[0].content)["stream_options"] == {"include_usage": True}

    await gw.flush()
    [event] = gw.sink.events
    assert (event.prompt_tokens, event.completion_tokens, event.tokens_estimated) == (5, 2, False)
    assert event.ttft_ms is not None


async def test_stream_options_from_the_client_are_preserved(make_gateway: MakeGateway) -> None:
    gw = make_gateway()
    gw.serve(stream_ok)
    body = {**CHAT, "stream": True, "stream_options": {"x": 1, "include_usage": False}}
    await gw.client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert json.loads(gw.seen[0].content)["stream_options"] == {"x": 1, "include_usage": True}


async def test_missing_engine_usage_is_estimated_and_flagged(make_gateway: MakeGateway) -> None:
    gw = make_gateway()
    no_usage = sse(*({"choices": [{"delta": {"content": str(i)}}]} for i in range(6)), "[DONE]")
    gw.serve(lambda r: httpx.Response(200, stream=Chunks([no_usage])))
    await gw.client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers=AUTH)
    await gw.flush()
    [event] = gw.sink.events
    assert event.tokens_estimated is True
    assert event.completion_tokens == 5


async def test_models_endpoint_lists_only_ready_names_of_the_callers_project(
    make_gateway: MakeGateway,
) -> None:
    from neuronix.router.domain import ModelRoute, RouteTarget

    gw = make_gateway(
        route_for("chat", "http://up0"), ModelRoute("down", "round_robin", (RouteTarget("d", ()),))
    )
    r = await gw.client.get("/v1/models", headers=AUTH)
    assert [m["id"] for m in r.json()["data"]] == ["chat"]


# ----------------------------------------------------------------------- request checks
async def test_authentication_and_inference_scope_are_required(make_gateway: MakeGateway) -> None:
    gw = make_gateway()
    r = await gw.client.post("/v1/chat/completions", json=CHAT)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["error"]["code"] == "invalid_api_key"  # OpenAI-shaped errors
    assert gw.seen == []

    mgmt_only = make_gateway(auth=FixedAuth(principal(scopes=frozenset({"management"}))))
    assert (
        await mgmt_only.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    ).status_code == 403

    viewer = make_gateway(auth=FixedAuth(principal(role=Role.VIEWER)))
    assert (
        await viewer.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    ).status_code == 403


@pytest.mark.parametrize(
    ("content", "status"),
    [(b"not json", 400), (b"[1]", 400), (json.dumps({"messages": []}).encode(), 400)],
)
async def test_bad_bodies_are_rejected_before_routing(
    make_gateway: MakeGateway, content: bytes, status: int
) -> None:
    gw = make_gateway()
    r = await gw.client.post("/v1/chat/completions", content=content, headers=AUTH)
    assert r.status_code == status
    assert gw.seen == []


async def test_oversized_bodies_get_413(make_gateway: MakeGateway) -> None:
    gw = make_gateway(max_body_bytes=100)
    r = await gw.client.post("/v1/chat/completions", json={**CHAT, "pad": "x" * 500}, headers=AUTH)
    assert r.status_code == 413
    assert gw.seen == []


async def test_unknown_model_is_404_and_a_loading_model_is_503_with_retry_after(
    make_gateway: MakeGateway,
) -> None:
    from neuronix.router.domain import ModelRoute, RouteTarget

    gw = make_gateway(ModelRoute("loading", "round_robin", (RouteTarget("d", ()),)))
    missing = await gw.client.post(
        "/v1/chat/completions", json={**CHAT, "model": "nope"}, headers=AUTH
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "model_not_found"
    loading = await gw.client.post(
        "/v1/chat/completions", json={**CHAT, "model": "loading"}, headers=AUTH
    )
    assert loading.status_code == 503
    assert loading.headers["retry-after"] == "5"
    await gw.flush()
    assert sorted(e.status_code for e in gw.sink.events) == [404, 503]  # every request counted


# -------------------------------------------------------------------------- rate limits
async def test_rpm_limit_per_key_with_retry_after(make_gateway: MakeGateway) -> None:
    clock = [1000.0]
    gw = make_gateway(limiter=InMemoryRateLimiter(lambda: clock[0]), default_rpm=2)
    for _ in range(2):
        assert (
            await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
        ).status_code == 200
    limited = await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    assert limited.status_code == 429
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    assert limited.json()["error"]["code"] == "rate_limit_exceeded"
    assert len(gw.seen) == 2  # the limited request never reached an engine
    clock[0] += 60
    assert (
        await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    ).status_code == 200


async def test_per_key_override_beats_the_default(make_gateway: MakeGateway) -> None:
    gw = make_gateway(
        limiter=InMemoryRateLimiter(lambda: 5.0),
        default_rpm=100,
        auth=FixedAuth(principal(rpm=1)),
    )
    assert (
        await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    ).status_code == 200
    assert (
        await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    ).status_code == 429


class FakeRedis:
    def __init__(self, *, broken: bool = False) -> None:
        self.counts: dict[str, int] = {}
        self.broken = broken

    def pipeline(self, transaction: bool = False) -> "FakeRedis":
        return self

    def incr(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1
        self._last = key

    def expire(self, key: str, seconds: int) -> None:
        return None

    async def execute(self) -> list[int]:
        if self.broken:
            raise ConnectionError("redis down")
        return [self.counts[self._last]]


async def test_redis_limiter_counts_and_fails_closed_or_open_as_configured() -> None:
    limiter = RedisRateLimiter(FakeRedis(), now=lambda: 120.0)
    await limiter.check("k", 1)
    from neuronix.core.errors import RateLimitedError

    with pytest.raises(RateLimitedError):
        await limiter.check("k", 1)

    closed = RedisRateLimiter(FakeRedis(broken=True))
    with pytest.raises(DependencyUnavailableError):
        await closed.check("k", 1)
    await RedisRateLimiter(FakeRedis(broken=True), fail_open=True).check("k", 1)


# ---------------------------------------------------------------------------- auth cache
async def test_auth_cache_serves_repeats_expires_and_never_caches_failures() -> None:
    inner = FixedAuth(principal())
    now = [0.0]
    cached = CachedAuthenticator(inner, ttl_seconds=30, now=lambda: now[0])
    for _ in range(3):
        await cached.authenticate("Bearer a")
    assert inner.calls == 1
    now[0] = 31
    await cached.authenticate("Bearer a")
    assert inner.calls == 2

    with pytest.raises(AuthenticationError):
        await cached.authenticate(None)
    inner.who = None
    with pytest.raises(AuthenticationError):
        await cached.authenticate("Bearer bad")
    with pytest.raises(AuthenticationError):
        await cached.authenticate("Bearer bad")  # still asks the real authenticator
    assert inner.calls == 5  # missing header, bad key, bad key again: none cached

    cached.invalidate_all()
    inner.who = principal()
    await cached.authenticate("Bearer a")
    assert inner.calls == 6


# ------------------------------------------------------------------------ retries
async def test_retries_another_endpoint_on_503_before_any_byte(make_gateway: MakeGateway) -> None:
    gw = make_gateway(route_for("chat", "http://bad", "http://good"))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if request.url.host == "bad" else chat_ok(request)

    gw.serve(handler)
    for _ in range(4):
        assert (
            await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
        ).status_code == 200
    assert {r.url.host for r in gw.seen} == {"bad", "good"}
    await gw.flush()
    assert all(e.status_code == 200 for e in gw.sink.events)
    assert gw.metric("neuronix_upstream_errors_total", reason="status_503") >= 1


async def test_connect_errors_are_retried_and_trip_the_breaker(make_gateway: MakeGateway) -> None:
    gw = make_gateway(
        route_for("chat", "http://dead", "http://good"),
        breaker=CircuitBreaker(failure_threshold=2),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "dead":
            raise httpx.ConnectError("refused")
        return chat_ok(request)

    gw.serve(handler)
    for _ in range(6):
        assert (
            await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
        ).status_code == 200
    assert gw.router.breaker.is_open("ep0")
    tried_dead = sum(r.url.host == "dead" for r in gw.seen)
    assert tried_dead == 2  # after the breaker opened it is no longer tried


async def test_all_endpoints_failing_gives_502_or_503(make_gateway: MakeGateway) -> None:
    gw = make_gateway(route_for("chat", "http://a", "http://b"))

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    gw.serve(refuse)
    r = await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    assert r.status_code == 502
    gw.serve(lambda request: httpx.Response(503))
    r = await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    assert r.status_code == 503
    assert r.headers["retry-after"] == "5"
    await gw.flush()
    assert [e.status_code for e in gw.sink.events] == [502, 503]


async def test_engine_4xx_and_500_are_passed_through_and_not_retried(
    make_gateway: MakeGateway,
) -> None:
    gw = make_gateway(route_for("chat", "http://a", "http://b"))
    gw.serve(lambda r: httpx.Response(400, json={"error": {"message": "bad param"}}))
    r = await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    assert (r.status_code, r.json()["error"]["message"]) == (400, "bad param")
    assert len(gw.seen) == 1
    gw.serve(lambda r: httpx.Response(500, json={"error": "boom"}))
    r = await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    assert r.status_code == 500
    assert len(gw.seen) == 2  # not retried: the engine may already have done work


async def test_non_streaming_timeout_does_not_retry(make_gateway: MakeGateway) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    gw = make_gateway(
        route_for("chat", "http://a", "http://b"),
        config=ProxyConfig(total_timeout=0.05),
        transport=httpx.MockTransport(slow),
    )
    r = await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    assert r.status_code == 504
    assert r.json()["error"]["code"] == "upstream_timeout"


async def test_stream_first_byte_timeout_retries_the_other_endpoint(
    make_gateway: MakeGateway,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "slow":
            await asyncio.sleep(5)
        return stream_ok(request)

    gw = make_gateway(
        route_for("chat", "http://slow", "http://fast"),
        config=ProxyConfig(first_byte_timeout=0.05),
        transport=httpx.MockTransport(handler),
    )
    r = await gw.client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers=AUTH)
    assert r.status_code == 200
    assert r.content == STREAM


# ------------------------------------------------------------------ mid-stream failures
async def test_stream_broken_after_first_byte_is_reported_in_band_and_not_retried(
    make_gateway: MakeGateway,
) -> None:
    body = Chunks([sse({"choices": [{"delta": {"content": "a"}}]})], then=httpx.ReadError("cut"))
    gw = make_gateway(
        route_for("chat", "http://a", "http://b"),
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, stream=body, headers={"content-type": "text/event-stream"}
            )
        ),
    )
    r = await gw.client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers=AUTH)
    assert r.status_code == 200  # headers were already sent
    assert b'"a"' in r.content
    assert b"upstream_error" in r.content  # the error arrives as an SSE event
    await gw.flush()
    [event] = gw.sink.events
    assert event.status_code == 502
    assert body.closed


async def test_idle_stream_is_cut_after_the_idle_timeout(make_gateway: MakeGateway) -> None:
    body = Chunks([sse({"choices": [{"delta": {"content": "a"}}]})], stall=True)
    gw = make_gateway(
        config=ProxyConfig(idle_timeout=0.05),
        transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=body)),
    )
    r = await gw.client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers=AUTH)
    assert b"upstream_timeout" in r.content
    await gw.flush()
    assert gw.sink.events[0].status_code == 504
    assert gw.router.in_flight("ep0") == 0


async def test_client_disconnect_cancels_upstream_and_is_counted_once(
    make_gateway: MakeGateway,
) -> None:
    body = Chunks([sse({"choices": [{"delta": {"content": "a"}}]})], stall=True)
    gw = make_gateway(
        config=ProxyConfig(idle_timeout=30),
        transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=body)),
    )
    response = await gw.proxy.forward(
        principal=principal(),
        endpoint="chat",
        path="/v1/chat/completions",
        body={**CHAT, "stream": True},
        model="chat",
        request_id="req_1",
    )
    iterator = response.body_iterator  # type: ignore[attr-defined]
    first = await iterator.__anext__()
    assert b'"a"' in first
    task = asyncio.ensure_future(iterator.__anext__())  # blocked waiting for the stalled engine
    await asyncio.sleep(0.01)
    task.cancel()  # what the server does when the client goes away
    with pytest.raises(asyncio.CancelledError):
        await task
    await iterator.aclose()
    await gw.flush()

    assert body.closed  # the upstream request was cancelled
    assert gw.router.in_flight("ep0") == 0
    [event] = gw.sink.events
    assert event.status_code == CANCELLED
    assert gw.router.breaker.is_open("ep0") is False  # a client leaving is not an engine failure


async def test_every_request_ends_in_exactly_one_usage_event(make_gateway: MakeGateway) -> None:
    gw = make_gateway()
    gw.serve(stream_ok)
    n = 5
    await asyncio.gather(
        *(
            gw.client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers=AUTH)
            for _ in range(n)
        )
    )
    await gw.flush()
    assert len(gw.sink.events) == n
    assert gw.router.in_flight("ep0") == 0
    assert gw.metric("neuronix_inflight_requests", model="chat") == 0


async def test_clock_is_used_for_event_timestamps(make_gateway: MakeGateway) -> None:
    gw = make_gateway()
    await gw.client.post("/v1/chat/completions", json=CHAT, headers=AUTH)
    await gw.flush()
    assert gw.sink.events[0].ts == FrozenClock().now()


# ------------------------------------------------------- the spoke's token for remote clusters
async def test_remote_endpoints_get_the_spokes_token_and_never_the_clients_credentials(
    make_gateway: MakeGateway,
) -> None:
    from neuronix.router.domain import Endpoint, ModelRoute, RouteTarget

    remote = Endpoint("ep0", "dep_1", "https://spoke.example", "served", bearer="spoke-token")
    local = Endpoint("ep1", "dep_2", "http://pod-1:8000", "served")
    gw = make_gateway(
        ModelRoute("remote", "round_robin", (RouteTarget("dep_1", (remote,)),)),
        ModelRoute("local", "round_robin", (RouteTarget("dep_2", (local,)),)),
    )
    await gw.client.post(
        "/v1/chat/completions",
        json={**CHAT, "model": "remote"},
        headers={"Authorization": "Bearer client-key"},
    )
    await gw.client.post(
        "/v1/chat/completions",
        json={**CHAT, "model": "local"},
        headers={"Authorization": "Bearer client-key"},
    )
    assert gw.seen[0].headers["authorization"] == "Bearer spoke-token"
    assert "authorization" not in gw.seen[1].headers  # in-cluster endpoints get no credentials
    assert all("client-key" not in str(r.headers) for r in gw.seen)
    assert "spoke-token" not in repr(remote)  # never in a log line or an assertion message
