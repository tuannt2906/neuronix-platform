"""The load-test script measures what it claims to (against a stub, not a real gateway)."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import httpx

SCRIPT = Path(__file__).parents[3] / "scripts" / "loadtest.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("loadtest", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sse(*events: object) -> bytes:
    return "".join(
        f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events
    ).encode()


async def test_streaming_load_reports_throughput_ttft_and_refusals() -> None:
    lt = load_script()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] % 4 == 0:
            return httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}})
        body = sse(
            {"choices": [{"delta": {"content": "a"}}]},
            {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 7}},
            "[DONE]",
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://gw"
    ) as client:
        report = await lt.run_load(client, model="m", workers=3, seconds=0.2, stream=True)
    summary = report.summary()
    assert summary["requests"] == calls["n"]
    assert summary["refused_429"] >= 1
    assert summary["ok"] == summary["requests"] - summary["refused_429"]
    assert summary["tokens_per_second"] > 0  # 7 completion tokens per ok request
    assert "p95" in summary["ttft_seconds"]
    assert "p99" in summary["latency_seconds"]


async def test_non_streaming_counts_tokens_and_connection_failures() -> None:
    lt = load_script()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("x-fail"):
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"usage": {"completion_tokens": 5}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://gw"
    ) as client:
        ok = await lt.one_request(client, "m", False, "hi")
        client.headers["x-fail"] = "1"
        failed = await lt.one_request(client, "m", False, "hi")
    assert (ok.status, ok.tokens) == (200, 5)
    assert failed.status == 0  # a dead connection is a sample with status 0, not an exception


def test_percentiles_are_nearest_rank() -> None:
    lt = load_script()
    values = [float(i) for i in range(1, 101)]
    assert lt._percentiles(values) == {"p50": 50.0, "p95": 95.0, "p99": 99.0, "max": 100.0}
    assert lt._percentiles([]) == {}
