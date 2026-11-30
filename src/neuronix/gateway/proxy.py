"""The inference proxy: routes a request, relays the response, and accounts for it.

Rules (docs/architecture/component-design.md section 11):

* the ``model`` field is rewritten to the engine's served name; client credentials never reach it;
* streaming responses are relayed chunk by chunk (never buffered) with first-byte, idle and total
  timeouts; a client disconnect cancels the upstream request;
* a request is retried on another endpoint only **before the first byte** reaches the client,
  and only for connect failures, first-byte timeouts of streams and 502/503/504 from the engine;
* every request ends in exactly one usage event, including cancelled and failed ones.
"""

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi.responses import Response, StreamingResponse

from neuronix.core.clock import Clock
from neuronix.core.errors import PlatformError, UpstreamError, UpstreamTimeoutError
from neuronix.core.logging import get_logger
from neuronix.core.usage import UsageEvent, UsageSink
from neuronix.gateway.metrics import InferenceMetrics
from neuronix.router.domain import ModelNotReadyError
from neuronix.router.router import Lease, Router
from neuronix.security.domain import Principal

_log = get_logger(__name__)
_RETRYABLE_STATUS = frozenset({502, 503, 504})
CANCELLED = 499  # nginx convention: the client went away
Settle = Callable[[int], Awaitable[None]]  # called once with the request's total tokens


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    first_byte_timeout: float = 120.0
    idle_timeout: float = 60.0
    total_timeout: float = 600.0
    max_retries: int = 2
    inject_stream_usage: bool = True


@dataclass(slots=True)
class _Accounting:
    """What we learn while relaying a response."""

    started: float
    model: str
    endpoint: str
    principal: Principal
    request_id: str | None
    deployment_id: str | None = None
    status: int = 200
    ttft: float | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated: bool = False
    events_seen: int = 0
    settle: Settle | None = None


def _usage_of(obj: Any) -> tuple[int, int] | None:
    usage = obj.get("usage") if isinstance(obj, dict) else None
    if not isinstance(usage, dict):
        return None
    try:
        return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return None


class InferenceProxy:
    def __init__(
        self,
        *,
        router: Router,
        client: httpx.AsyncClient,
        config: ProxyConfig,
        usage: UsageSink,
        metrics: InferenceMetrics,
        clock: Clock,
    ) -> None:
        self._router = router
        self._client = client
        self._cfg = config
        self._usage = usage
        self._metrics = metrics
        self._clock = clock
        self._background: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ public
    async def forward(
        self,
        *,
        principal: Principal,
        endpoint: str,  # "chat" | "completion" | "embedding"
        path: str,
        body: dict[str, Any],
        model: str,
        request_id: str | None,
        settle: Settle | None = None,
    ) -> Response:
        stream = bool(body.get("stream"))
        acct = _Accounting(time.monotonic(), model, endpoint, principal, request_id, settle=settle)
        try:
            lease, upstream = await self._open(
                principal, model, path, body, stream, request_id, acct
            )
        except PlatformError as exc:
            self._finish(acct, status=exc.http_status)  # every request ends in one usage event
            raise
        self._metrics.inflight.labels(model).inc()
        if upstream.status_code >= 400 or not stream:
            return await self._buffered(lease, upstream, acct)
        return StreamingResponse(
            self._relay(lease, upstream, acct),
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "text/event-stream"),
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def aclose(self) -> None:
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)

    # ----------------------------------------------------------------- opening
    async def _open(
        self,
        principal: Principal,
        model: str,
        path: str,
        body: dict[str, Any],
        stream: bool,
        request_id: str | None,
        acct: _Accounting,
    ) -> tuple[Lease, httpx.Response]:
        exclude: set[str] = set()
        last_status: int | None = None
        for _ in range(self._cfg.max_retries + 1):
            try:
                lease = self._router.route(principal.project_id, model, exclude=frozenset(exclude))
            except ModelNotReadyError:
                if last_status is None:
                    raise  # nothing was tried: report "model not ready"
                break  # we ran out of healthy endpoints while retrying
            endpoint = lease.endpoint
            acct.deployment_id = endpoint.deployment_id
            request = self._client.build_request(
                "POST",
                endpoint.url + path,
                json=self._payload(body, endpoint.served_model_name, stream),
                headers=self._upstream_headers(endpoint.bearer, request_id),
            )
            wait = self._cfg.first_byte_timeout if stream else self._cfg.total_timeout
            try:
                upstream = await asyncio.wait_for(self._client.send(request, stream=True), wait)
            except (httpx.TransportError, TimeoutError) as exc:
                timed_out = isinstance(exc, TimeoutError | httpx.TimeoutException)
                self._fail_endpoint(lease, "timeout" if timed_out else "connect")
                exclude.add(endpoint.id)
                last_status = 504 if timed_out else 502
                if timed_out and not stream:
                    # The whole budget is spent: retrying would double the client's wait.
                    raise UpstreamTimeoutError() from exc
                continue
            if upstream.status_code in _RETRYABLE_STATUS:
                await upstream.aclose()
                self._fail_endpoint(lease, f"status_{upstream.status_code}")
                exclude.add(endpoint.id)
                last_status = upstream.status_code
                continue
            return lease, upstream
        if last_status == 503:
            raise ModelNotReadyError(
                f"model {model!r} is overloaded or loading", headers={"Retry-After": "5"}
            )
        raise UpstreamError(f"no endpoint of model {model!r} answered")

    @staticmethod
    def _upstream_headers(bearer: str | None, request_id: str | None) -> dict[str, str] | None:
        """Only what the engine needs: the request id, and the spoke's token for remote clusters.
        The client's own credentials are never forwarded."""
        headers: dict[str, str] = {}
        if request_id:
            headers["X-Request-ID"] = request_id
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        return headers or None

    def _payload(self, body: dict[str, Any], served_name: str, stream: bool) -> dict[str, Any]:
        payload = {**body, "model": served_name}
        if stream and self._cfg.inject_stream_usage:
            options = payload.get("stream_options")
            payload["stream_options"] = {
                **(options if isinstance(options, dict) else {}),
                "include_usage": True,
            }
        return payload

    def _fail_endpoint(self, lease: Lease, reason: str) -> None:
        self._router.report(lease.endpoint.id, ok=False)
        lease.release()
        self._metrics.upstream_errors.labels(reason).inc()

    # --------------------------------------------------------------- responses
    async def _buffered(
        self, lease: Lease, upstream: httpx.Response, acct: _Accounting
    ) -> Response:
        try:
            async with asyncio.timeout(self._cfg.total_timeout):
                content = await upstream.aread()
        except (httpx.HTTPError, TimeoutError) as exc:
            self._router.report(lease.endpoint.id, ok=False)
            self._finish(acct, status=504 if isinstance(exc, TimeoutError) else 502, lease=lease)
            raise (
                UpstreamTimeoutError() if isinstance(exc, TimeoutError) else UpstreamError()
            ) from exc
        finally:
            await upstream.aclose()
        self._router.report(lease.endpoint.id, ok=upstream.status_code < 500)
        acct.status = upstream.status_code
        if upstream.status_code == 200:
            with contextlib.suppress(ValueError):
                usage = _usage_of(json.loads(content))
                if usage:
                    acct.prompt_tokens, acct.completion_tokens = usage
        acct.ttft = time.monotonic() - acct.started
        self._finish(acct, status=upstream.status_code, lease=lease)
        return Response(
            content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
        )

    async def _relay(
        self, lease: Lease, upstream: httpx.Response, acct: _Accounting
    ) -> AsyncIterator[bytes]:
        chunks = upstream.aiter_raw().__aiter__()
        status, ok = upstream.status_code, True
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(chunks.__anext__(), self._cfg.idle_timeout)
                except StopAsyncIteration:
                    break
                if acct.ttft is None:
                    acct.ttft = time.monotonic() - acct.started
                self._observe(chunk, acct)
                yield chunk
        except (httpx.HTTPError, TimeoutError) as exc:
            status, ok = (504 if isinstance(exc, TimeoutError) else 502), False
            self._metrics.upstream_errors.labels(
                "stream_timeout" if status == 504 else "stream_broken"
            ).inc()
            _log.warning("stream_interrupted", model=acct.model, error=type(exc).__name__)
            error = {
                "error": {
                    "message": "the model endpoint stopped answering",
                    "type": "server_error",
                    "code": "upstream_timeout" if status == 504 else "upstream_error",
                    "param": None,
                }
            }
            yield f"data: {json.dumps(error)}\n\n".encode()
        except (asyncio.CancelledError, GeneratorExit):
            status, ok = (
                CANCELLED,
                True,
            )  # the client left: count it, but it is not an endpoint failure
            raise
        finally:
            with contextlib.suppress(Exception):
                await upstream.aclose()  # cancels the upstream request
            self._router.report(lease.endpoint.id, ok=ok)
            self._finish(acct, status=status, lease=lease)

    @staticmethod
    def _observe(chunk: bytes, acct: _Accounting) -> None:
        acct.events_seen += chunk.count(b"data: ")
        if b'"usage"' not in chunk:
            return
        for line in chunk.split(b"\n"):
            if line.startswith(b"data: ") and b'"usage"' in line:
                with contextlib.suppress(ValueError):
                    usage = _usage_of(json.loads(line[6:]))
                    if usage:
                        acct.prompt_tokens, acct.completion_tokens = usage

    # -------------------------------------------------------------- accounting
    def _finish(self, acct: _Accounting, *, status: int, lease: Lease | None = None) -> None:
        if lease is not None:
            lease.release()
            self._metrics.inflight.labels(acct.model).dec()
        acct.status = status
        if acct.completion_tokens == 0 and acct.events_seen > 2 and status == 200:
            # The engine reported no usage: estimate from the number of content events.
            acct.completion_tokens, acct.estimated = acct.events_seen - 2, True
        duration = time.monotonic() - acct.started
        m = self._metrics
        model = acct.model if acct.deployment_id else "unknown"  # bounded label cardinality
        m.requests.labels(model, acct.endpoint, str(status)).inc()
        m.duration.labels(model, acct.endpoint).observe(duration)
        if acct.ttft is not None:
            m.ttft.labels(model).observe(acct.ttft)
            if acct.completion_tokens > 1 and status == 200:
                m.tpot.labels(model).observe(
                    max(duration - acct.ttft, 0) / (acct.completion_tokens - 1)
                )
        m.tokens.labels(model, "prompt").inc(acct.prompt_tokens)
        m.tokens.labels(model, "completion").inc(acct.completion_tokens)
        event = UsageEvent(
            ts=self._clock.now(),
            model_name=model,
            endpoint=acct.endpoint,
            status_code=status,
            duration_ms=int(duration * 1000),
            project_id=acct.principal.project_id,
            api_key_id=acct.principal.key_id,
            deployment_id=acct.deployment_id,
            prompt_tokens=acct.prompt_tokens,
            completion_tokens=acct.completion_tokens,
            tokens_estimated=acct.estimated,
            ttft_ms=int(acct.ttft * 1000) if acct.ttft is not None else None,
            request_id=acct.request_id,
        )
        self._spawn(self._usage.emit(event))
        if acct.settle is not None:  # quotas: add the real tokens, free the concurrency slot
            self._spawn(acct.settle(acct.prompt_tokens + acct.completion_tokens))

    def _spawn(self, work: Awaitable[None]) -> None:
        task = asyncio.get_running_loop().create_task(_swallow(work))
        self._background.add(task)
        task.add_done_callback(self._background.discard)


async def _swallow(work: Awaitable[None]) -> None:
    """Background bookkeeping must never raise into the event loop."""
    try:
        await work
    except Exception:
        _log.warning("request_bookkeeping_failed")
