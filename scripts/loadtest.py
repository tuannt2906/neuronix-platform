"""A small closed-loop load test for the inference gateway (OpenAI-compatible chat).

Each of N workers sends requests back to back for a fixed time. It reports throughput, latency and
(for streams) time to first token and tokens per second, plus how many requests were refused (429)
or failed. Use it to record baselines and to drive failure drills: kill an endpoint, a cluster or
Redis while it runs and watch the error and 429 counts.

    NEURONIX_API_KEY=nx_... uv run python scripts/loadtest.py --model chat \
        --workers 16 --seconds 60 --stream

Numbers depend entirely on the machine and the engine. The ``mock`` engine measures the platform;
a real engine measures the model. Record both, with the hardware, before quoting either.
"""

import argparse
import asyncio
import json
import math
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass, field

import httpx


@dataclass
class Sample:
    status: int
    seconds: float
    ttft: float | None = None
    tokens: int = 0


@dataclass
class Report:
    samples: list[Sample] = field(default_factory=list)
    wall_seconds: float = 0.0

    def _rate(self, count: int) -> float:
        return round(count / self.wall_seconds, 2) if self.wall_seconds else 0.0

    def summary(self) -> dict[str, object]:
        ok = [s for s in self.samples if s.status == 200]
        lat = sorted(s.seconds for s in ok)
        ttft = sorted(s.ttft for s in ok if s.ttft is not None)
        tokens = sum(s.tokens for s in ok)
        return {
            "requests": len(self.samples),
            "ok": len(ok),
            "statuses": dict(Counter(str(s.status) for s in self.samples)),
            "refused_429": sum(1 for s in self.samples if s.status == 429),
            "wall_seconds": round(self.wall_seconds, 2),
            "requests_per_second": self._rate(len(ok)),
            "tokens_per_second": self._rate(tokens),
            "latency_seconds": _percentiles(lat),
            "ttft_seconds": _percentiles(ttft),
        }


def _percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {}

    def at(p: float) -> float:
        return round(values[min(len(values) - 1, max(0, math.ceil(p * len(values)) - 1))], 4)

    return {"p50": at(0.5), "p95": at(0.95), "p99": at(0.99), "max": round(values[-1], 4)}


async def one_request(client: httpx.AsyncClient, model: str, stream: bool, prompt: str) -> Sample:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": stream}
    if stream:
        body["stream_options"] = {"include_usage": True}
    start = time.perf_counter()
    try:
        if not stream:
            r = await client.post("/v1/chat/completions", json=body)
            tokens = 0
            if r.status_code == 200:
                tokens = int(r.json().get("usage", {}).get("completion_tokens", 0))
            return Sample(r.status_code, time.perf_counter() - start, tokens=tokens)
        async with client.stream("POST", "/v1/chat/completions", json=body) as r:
            ttft: float | None = None
            tokens = 0
            async for line in r.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                if ttft is None:
                    ttft = time.perf_counter() - start
                try:
                    usage = json.loads(line[6:]).get("usage")
                except ValueError:
                    continue
                if usage:
                    tokens = int(usage.get("completion_tokens", 0))
            return Sample(r.status_code, time.perf_counter() - start, ttft, tokens)
    except httpx.HTTPError:
        return Sample(0, time.perf_counter() - start)  # status 0: the connection failed


async def run_load(
    client: httpx.AsyncClient,
    *,
    model: str,
    workers: int,
    seconds: float,
    stream: bool,
    prompt: str = "Tell me about GPUs.",
) -> Report:
    report = Report()
    deadline = time.perf_counter() + seconds

    async def worker() -> None:
        while time.perf_counter() < deadline:
            report.samples.append(await one_request(client, model, stream, prompt))

    start = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(workers)))
    report.wall_seconds = time.perf_counter() - start
    return report


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--gateway", default="http://localhost:8080")
    p.add_argument("--model", required=True, help="a deployment slug or alias")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--seconds", type=float, default=30)
    p.add_argument("--stream", action="store_true")
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = p.parse_args()
    key = os.environ.get("NEURONIX_API_KEY")
    if not key:
        print("set NEURONIX_API_KEY", file=sys.stderr)
        return 2
    limits = httpx.Limits(max_connections=args.workers * 2)
    async with httpx.AsyncClient(
        base_url=args.gateway,
        headers={"Authorization": f"Bearer {key}"},
        timeout=httpx.Timeout(120.0),
        limits=limits,
    ) as client:
        report = await run_load(
            client, model=args.model, workers=args.workers, seconds=args.seconds, stream=args.stream
        )
    summary = report.summary()
    print(json.dumps(summary, indent=None if args.json else 2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
