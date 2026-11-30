import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from neuronix.runtimes.mock.server import MockConfig, build_mock_app


def client(**cfg) -> httpx.AsyncClient:  # type: ignore[no-untyped-def]
    app = build_mock_app(MockConfig(served_model="m1", ttft_ms=0, tpot_ms=0, **cfg))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mock")


async def sse(response: httpx.Response) -> AsyncIterator[str]:
    async for line in response.aiter_lines():
        if line.startswith("data: "):
            yield line[6:]


CHAT = {"model": "m1", "messages": [{"role": "user", "content": "hello there general"}]}


async def test_health_models_and_loading_phase() -> None:
    async with client(startup_delay_s=0.3) as c:
        assert (await c.get("/health")).status_code == 503  # running but not loaded
        assert (await c.get("/v1/models")).status_code == 503
        assert (await c.post("/v1/chat/completions", json=CHAT)).status_code == 503
        await asyncio.sleep(0.35)
        assert (await c.get("/health")).json() == {"status": "ok"}
        models = (await c.get("/v1/models")).json()
        assert [m["id"] for m in models["data"]] == ["m1"]


async def test_chat_completion_shape_and_usage() -> None:
    async with client(output_tokens=5) as c:
        body = (await c.post("/v1/chat/completions", json=CHAT)).json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert body["choices"][0]["message"]["content"].split() == [f"tok{i}" for i in range(5)]
    assert body["usage"] == {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}


async def test_max_tokens_caps_the_output() -> None:
    async with client(output_tokens=50) as c:
        body = (await c.post("/v1/chat/completions", json={**CHAT, "max_tokens": 2})).json()
    assert body["usage"]["completion_tokens"] == 2


async def test_streaming_chunks_usage_and_done() -> None:
    async with client(output_tokens=3) as c:
        r = await c.post(
            "/v1/chat/completions",
            json={**CHAT, "stream": True, "stream_options": {"include_usage": True}},
        )
        assert r.headers["content-type"].startswith("text/event-stream")
        events = [e async for e in sse(r)]
    assert events[-1] == "[DONE]"
    payloads = [json.loads(e) for e in events[:-1]]
    assert payloads[0]["choices"][0]["delta"]["role"] == "assistant"
    content = "".join(p["choices"][0]["delta"].get("content", "") for p in payloads if p["choices"])
    assert content.split() == ["tok0", "tok1", "tok2"]
    assert payloads[-1]["usage"] == {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6}
    assert payloads[-2]["choices"][0]["finish_reason"] in ("stop", "length")


async def test_streaming_without_usage_option_omits_usage() -> None:
    async with client(output_tokens=2) as c:
        r = await c.post("/v1/chat/completions", json={**CHAT, "stream": True})
        events = [e async for e in sse(r)]
    assert not any("usage" in e for e in events if e != "[DONE]")


async def test_completions_and_embeddings() -> None:
    async with client(output_tokens=2, embedding_dim=4) as c:
        comp = (await c.post("/v1/completions", json={"model": "m1", "prompt": "a b"})).json()
        assert comp["choices"][0]["text"].split() == ["tok0", "tok1"]
        emb = (await c.post("/v1/embeddings", json={"model": "m1", "input": ["x", "y"]})).json()
        again = (await c.post("/v1/embeddings", json={"model": "m1", "input": ["x"]})).json()
    vectors = [d["embedding"] for d in emb["data"]]
    assert [len(v) for v in vectors] == [4, 4]
    assert vectors[0] == again["data"][0]["embedding"]  # deterministic
    assert vectors[0] != vectors[1]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", {"model": "m1"}),
        ("/v1/embeddings", {"model": "m1"}),
        ("/v1/completions", [1]),
    ],
)
async def test_invalid_requests_are_400_openai_errors(path: str, body: object) -> None:
    async with client() as c:
        r = await c.post(path, json=body)
    assert r.status_code == 400
    assert set(r.json()["error"]) == {"message", "type", "code", "param"}


@pytest.mark.parametrize(("mode", "status"), [("500", 500), ("503", 503)])
async def test_failure_injection(mode: str, status: int) -> None:
    async with client(fail_rate=1.0, fail_mode=mode) as c:
        assert (await c.post("/v1/chat/completions", json=CHAT)).status_code == status
    async with client(fail_rate=0.0, fail_mode=mode) as c:
        assert (await c.post("/v1/chat/completions", json=CHAT)).status_code == 200


async def test_disconnect_mid_stream_fails_the_request() -> None:
    """The injected disconnect aborts the response. (Truly partial streams are exercised against a
    real server in the integration tests; ASGITransport only returns once the app has finished.)"""
    async with client(output_tokens=10, fail_rate=1.0, fail_mode="disconnect_mid_stream") as c:
        with pytest.raises(ConnectionResetError):
            await c.post("/v1/chat/completions", json={**CHAT, "stream": True})


async def test_metrics_use_vllm_names_and_count_tokens() -> None:
    async with client(output_tokens=4) as c:
        await c.post("/v1/chat/completions", json=CHAT)
        text = (await c.get("/metrics")).text
    for name in (
        "vllm:num_requests_running",
        "vllm:num_requests_waiting",
        "vllm:gpu_cache_usage_perc",
    ):
        assert name in text
    assert "vllm:generation_tokens_total 4.0" in text


def test_config_from_environment() -> None:
    cfg = MockConfig.from_env(
        {
            "MOCK_SERVED_MODEL": "x",
            "MOCK_TTFT_MS": "7",
            "MOCK_FAIL_RATE": "0.5",
            "MOCK_CRASH_AFTER_S": "9",
        }
    )
    assert (cfg.served_model, cfg.ttft_ms, cfg.fail_rate, cfg.crash_after_s) == ("x", 7, 0.5, 9.0)
    assert MockConfig.from_env({}).crash_after_s is None
