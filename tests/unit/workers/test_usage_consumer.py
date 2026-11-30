"""The usage consumer: batches events from the stream into storage, acknowledging only afterwards."""

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.fakes import memory_serving
from tests.fakes.memory_db import MemoryDb

from neuronix.core.usage import UsageEvent
from neuronix.workers.usage import UsageConsumer


def event(model: str = "chat", **kw: Any) -> UsageEvent:
    base = {
        "ts": datetime(2026, 1, 1, tzinfo=UTC),
        "model_name": model,
        "endpoint": "chat",
        "status_code": 200,
        "duration_ms": 12,
        "project_id": "prj_1",
        "prompt_tokens": 3,
        "completion_tokens": 2,
    }
    return UsageEvent(**{**base, **kw})


class FakeStream:
    def __init__(self, events: list[UsageEvent]) -> None:
        self.pending = [(f"{i}-0", e) for i, e in enumerate(events)]
        self.acked: list[str] = []
        self.group_ready = False

    async def ensure_group(self) -> None:
        self.group_ready = True

    async def read_batch(
        self, consumer: str, *, count: int, block_ms: int
    ) -> list[tuple[str, UsageEvent]]:
        batch, self.pending = self.pending[:count], self.pending[count:]
        return batch

    async def ack(self, ids: list[str]) -> None:
        self.acked += ids


def test_event_json_round_trip_keeps_every_field() -> None:
    e = event(ttft_ms=40, request_id="req_1", tokens_estimated=True)
    assert UsageEvent.from_json(e.to_json()) == e


async def test_events_are_stored_then_acknowledged() -> None:
    db, stream = MemoryDb(), FakeStream([event("a"), event("b")])
    consumer = UsageConsumer(stream=stream, uow_factory=db.uow, consumer="w1")
    assert await consumer.run_once() == 2
    assert [r["model_name"] for r in db.usage] == ["a", "b"]
    assert stream.acked == ["0-0", "1-0"]
    assert await consumer.run_once() == 0


async def test_batches_respect_the_batch_size() -> None:
    db, stream = MemoryDb(), FakeStream([event(f"m{i}") for i in range(5)])
    consumer = UsageConsumer(stream=stream, uow_factory=db.uow, consumer="w1", batch_size=2)
    assert [await consumer.run_once() for _ in range(4)] == [2, 2, 1, 0]
    assert len(db.usage) == 5


async def test_a_poison_row_is_dropped_without_blocking_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = memory_serving.Usage.add_many

    async def add_many(self: memory_serving.Usage, rows: list[dict[str, Any]]) -> None:
        if any(r["model_name"] == "poison" for r in rows):
            raise ValueError("cannot store")
        await original(self, rows)

    monkeypatch.setattr(memory_serving.Usage, "add_many", add_many)
    db = MemoryDb()
    stream = FakeStream([event("a"), event("poison"), event("c")])
    consumer = UsageConsumer(stream=stream, uow_factory=db.uow, consumer="w1")
    assert await consumer.run_once() == 3
    assert [r["model_name"] for r in db.usage] == ["a", "c"]
    assert len(stream.acked) == 3  # the poison event is acknowledged so it cannot wedge the stream
