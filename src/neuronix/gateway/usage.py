"""Usage event sinks: in-memory (tests) and a Redis Stream (production)."""

from typing import Any

from neuronix.core.logging import get_logger
from neuronix.core.usage import UsageEvent

_log = get_logger(__name__)
STREAM = "neuronix:usage"
GROUP = "usage-writers"
MAX_LEN = 200_000  # approximate cap: a stalled consumer must not grow Redis without bound


class InMemoryUsageSink:
    def __init__(self) -> None:
        self.events: list[UsageEvent] = []

    async def emit(self, event: UsageEvent) -> None:
        self.events.append(event)


class RedisUsageStream:
    """Producer (gateway) and consumer (worker) sides of the usage stream."""

    def __init__(self, redis: Any, *, stream: str = STREAM) -> None:
        self._r = redis
        self._stream = stream

    async def emit(self, event: UsageEvent) -> None:
        try:
            await self._r.xadd(
                self._stream, {"e": event.to_json()}, maxlen=MAX_LEN, approximate=True
            )
        except Exception:
            _log.warning("usage_event_dropped", model=event.model_name)  # never fail the request

    # --- consumer side -------------------------------------------------------------------
    async def ensure_group(self) -> None:
        try:
            await self._r.xgroup_create(self._stream, GROUP, id="0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def read_batch(
        self, consumer: str, *, count: int, block_ms: int
    ) -> list[tuple[str, UsageEvent]]:
        # First re-deliver anything this consumer read before but never acknowledged.
        for start in ("0", ">"):
            response = await self._r.xreadgroup(
                GROUP,
                consumer,
                {self._stream: start},
                count=count,
                block=block_ms if start == ">" else None,
            )
            batch = [
                (msg_id, UsageEvent.from_json(fields[b"e"] if b"e" in fields else fields["e"]))
                for _, messages in response
                for msg_id, fields in messages
            ]
            if batch:
                return batch
        return []

    async def ack(self, ids: list[str]) -> None:
        if ids:
            await self._r.xack(self._stream, GROUP, *ids)
