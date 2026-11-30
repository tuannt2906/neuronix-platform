"""The mock inference server: OpenAI-compatible HTTP with configurable latency and failures.

It is a real HTTP server, so the gateway, router and controller cannot tell it from an engine.
Configuration comes from ``MOCK_*`` environment variables (see ``MockRuntimeAdapter``).
"""

import asyncio
import hashlib
import json
import os
import random
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST


@dataclass(frozen=True)
class MockConfig:
    served_model: str = "mock-model"
    ttft_ms: int = 20
    tpot_ms: int = 5
    output_tokens: int = 16
    startup_delay_s: float = 0.0
    fail_rate: float = 0.0
    fail_mode: str = "500"
    embedding_dim: int = 8
    crash_after_s: float | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "MockConfig":
        e = os.environ if env is None else env
        crash = e.get("MOCK_CRASH_AFTER_S")
        return cls(
            served_model=e.get("MOCK_SERVED_MODEL", "mock-model"),
            ttft_ms=int(e.get("MOCK_TTFT_MS", "20")),
            tpot_ms=int(e.get("MOCK_TPOT_MS", "5")),
            output_tokens=int(e.get("MOCK_OUTPUT_TOKENS", "16")),
            startup_delay_s=float(e.get("MOCK_STARTUP_DELAY_S", "0")),
            fail_rate=float(e.get("MOCK_FAIL_RATE", "0")),
            fail_mode=e.get("MOCK_FAIL_MODE", "500"),
            embedding_dim=int(e.get("MOCK_EMBEDDING_DIM", "8")),
            crash_after_s=float(crash) if crash else None,
        )


def _error(status: int, message: str, code: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": "mock_error", "code": code, "param": None}},
        status_code=status,
    )


def _count_words(text: str) -> int:
    return len(text.split())


def _prompt_text(body: dict[str, Any]) -> str:
    if "messages" in body:
        parts = []
        for m in body["messages"]:
            c = m.get("content", "")
            parts.append(c if isinstance(c, str) else " ".join(p.get("text", "") for p in c))
        return " ".join(parts)
    prompt = body.get("prompt", "")
    return prompt if isinstance(prompt, str) else " ".join(prompt)


def build_mock_app(config: MockConfig) -> FastAPI:
    started = time.monotonic()
    registry = CollectorRegistry()
    running = Gauge("vllm:num_requests_running", "running", registry=registry)
    waiting = Gauge("vllm:num_requests_waiting", "waiting", registry=registry)
    kv = Gauge("vllm:gpu_cache_usage_perc", "kv cache", registry=registry)
    prompt_total = Counter("vllm:prompt_tokens_total", "prompt tokens", registry=registry)
    gen_total = Counter("vllm:generation_tokens_total", "generated tokens", registry=registry)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if config.crash_after_s is not None:  # simulates a crash-looping engine
            asyncio.get_running_loop().call_later(config.crash_after_s, os._exit, 1)
        yield

    app = FastAPI(
        title="Neuronix mock runtime",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    def ready() -> bool:
        return time.monotonic() - started >= config.startup_delay_s

    waiting.set(0)  # the mock has no queue; the gauge exists so dashboards render

    @app.get("/health")
    async def health() -> Response:
        if not ready():
            return JSONResponse({"status": "loading"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/v1/models")
    async def models() -> Response:
        if not ready():
            return _error(503, "model is still loading", "loading")
        return JSONResponse(
            {
                "object": "list",
                "data": [{"id": config.served_model, "object": "model", "owned_by": "mock"}],
            }
        )

    async def injected_failure(stream: bool) -> Response | None:
        if config.fail_rate and random.random() < config.fail_rate:  # noqa: S311
            if config.fail_mode == "500":
                return _error(500, "injected failure", "mock_failure")
            if config.fail_mode == "503":
                return _error(503, "injected overload", "overloaded")
            if config.fail_mode == "hang":
                await asyncio.sleep(3600)
        return None

    def completion_chunks(
        kind: str, body: dict[str, Any], prompt_tokens: int, n_out: int
    ) -> AsyncIterator[bytes]:
        model = body.get("model", config.served_model)
        cid = (
            f"mock-{hashlib.md5(str(time.time()).encode(), usedforsecurity=False).hexdigest()[:12]}"
        )
        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        disconnect = config.fail_mode == "disconnect_mid_stream" and (
            config.fail_rate and random.random() < config.fail_rate  # noqa: S311
        )

        def chunk(delta: dict[str, Any] | None, text: str | None, finish: str | None) -> bytes:
            choice: dict[str, Any] = {"index": 0, "finish_reason": finish}
            if kind == "chat":
                choice["delta"] = delta or {}
                obj = "chat.completion.chunk"
            else:
                choice["text"] = text or ""
                obj = "text_completion"
            payload = {
                "id": cid,
                "object": obj,
                "created": int(time.time()),
                "model": model,
                "choices": [choice],
            }
            return f"data: {json.dumps(payload)}\n\n".encode()

        async def gen() -> AsyncIterator[bytes]:
            running.inc()
            try:
                await asyncio.sleep(config.ttft_ms / 1000)
                if kind == "chat":
                    yield chunk({"role": "assistant", "content": ""}, None, None)
                for i in range(n_out):
                    if disconnect and i == 2:
                        raise ConnectionResetError("injected mid-stream disconnect")
                    if i:
                        await asyncio.sleep(config.tpot_ms / 1000)
                    token = f"tok{i} "
                    yield chunk({"content": token}, token, None)
                yield chunk(
                    {}, "", "length" if n_out >= int(body.get("max_tokens") or 10**9) else "stop"
                )
                if include_usage:
                    usage = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": n_out,
                            "total_tokens": prompt_tokens + n_out,
                        },
                    }
                    yield f"data: {json.dumps(usage)}\n\n".encode()
                yield b"data: [DONE]\n\n"
                prompt_total.inc(prompt_tokens)
                gen_total.inc(n_out)
            finally:
                running.dec()

        return gen()

    async def handle(kind: str, request: Request) -> Response:
        if not ready():
            return _error(503, "model is still loading", "loading")
        try:
            body = await request.json()
            assert isinstance(body, dict)
            if kind == "chat" and not isinstance(body.get("messages"), list):
                raise ValueError("messages is required")
        except (ValueError, AssertionError) as exc:
            return _error(400, str(exc) or "invalid JSON body", "invalid_request")
        stream = bool(body.get("stream"))
        failure = await injected_failure(stream)
        if failure is not None:
            return failure
        prompt = _prompt_text(body)
        prompt_tokens = max(_count_words(prompt), 1)
        n_out = min(int(body.get("max_tokens") or config.output_tokens), config.output_tokens)
        kv.set(min(0.99, prompt_tokens / 4096))
        if stream:
            return StreamingResponse(
                completion_chunks(kind, body, prompt_tokens, n_out), media_type="text/event-stream"
            )
        await asyncio.sleep((config.ttft_ms + config.tpot_ms * n_out) / 1000)
        text = "".join(f"tok{i} " for i in range(n_out))
        prompt_total.inc(prompt_tokens)
        gen_total.inc(n_out)
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": n_out,
            "total_tokens": prompt_tokens + n_out,
        }
        model = body.get("model", config.served_model)
        if kind == "chat":
            choice = {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text},
            }
            return JSONResponse(
                {
                    "id": "mock",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [choice],
                    "usage": usage,
                }
            )
        choice = {"index": 0, "finish_reason": "stop", "text": text}
        return JSONResponse(
            {
                "id": "mock",
                "object": "text_completion",
                "created": int(time.time()),
                "model": model,
                "choices": [choice],
                "usage": usage,
            }
        )

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        return await handle("chat", request)

    @app.post("/v1/completions")
    async def completions(request: Request) -> Response:
        return await handle("completion", request)

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> Response:
        if not ready():
            return _error(503, "model is still loading", "loading")
        try:
            body = await request.json()
            raw = body["input"]
        except (ValueError, KeyError, TypeError):
            return _error(400, "input is required", "invalid_request")
        inputs = [raw] if isinstance(raw, str) else list(raw)
        failure = await injected_failure(False)
        if failure is not None:
            return failure

        def vector(text: str) -> list[float]:
            digest = hashlib.sha256(str(text).encode()).digest()
            return [(digest[i % len(digest)] - 128) / 128 for i in range(config.embedding_dim)]

        tokens = sum(_count_words(str(t)) for t in inputs) or 1
        return JSONResponse(
            {
                "object": "list",
                "model": body.get("model", config.served_model),
                "data": [
                    {"object": "embedding", "index": i, "embedding": vector(t)}
                    for i, t in enumerate(inputs)
                ],
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            }
        )

    return app
