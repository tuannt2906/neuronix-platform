"""Usage consumer: drains the usage stream into ``usage_records`` in batches."""

import asyncio
from collections.abc import Callable
from types import TracebackType
from typing import Any, Protocol, Self

from neuronix.core.logging import get_logger
from neuronix.core.usage import UsageEvent

_log = get_logger(__name__)


class UsageStreamReader(Protocol):
    async def ensure_group(self) -> None: ...
    async def read_batch(
        self, consumer: str, *, count: int, block_ms: int
    ) -> list[tuple[str, UsageEvent]]: ...
    async def ack(self, ids: list[str]) -> None: ...


class UsageStore(Protocol):
    async def add_many(self, rows: list[dict[str, Any]]) -> None: ...


class UsageUnitOfWork(Protocol):
    @property
    def usage(self) -> UsageStore: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class UsageConsumer:
    def __init__(
        self,
        *,
        stream: UsageStreamReader,
        uow_factory: Callable[[], UsageUnitOfWork],
        consumer: str,
        batch_size: int = 200,
        block_ms: int = 1000,
    ) -> None:
        self._stream = stream
        self._uow = uow_factory
        self._consumer = consumer
        self._batch = batch_size
        self._block = block_ms

    async def run_once(self) -> int:
        """Store one batch and acknowledge it. Returns how many events were read."""
        batch = await self._stream.read_batch(
            self._consumer, count=self._batch, block_ms=self._block
        )
        if not batch:
            return 0
        ids = [i for i, _ in batch]
        rows = [e.to_row() for _, e in batch]
        try:
            await self._store(rows)
        except Exception:
            # One poison row must not block the stream: retry rows individually, drop the bad ones.
            _log.warning("usage_batch_failed_retrying_individually", size=len(rows))
            for row in rows:
                try:
                    await self._store([row])
                except Exception:
                    _log.error("usage_event_dropped", model=row.get("model_name"))
        await self._stream.ack(ids)
        return len(batch)

    async def _store(self, rows: list[dict[str, Any]]) -> None:
        async with self._uow() as uow:
            await uow.usage.add_many(rows)
            await uow.commit()

    async def run(self, stop: asyncio.Event) -> None:
        await self._stream.ensure_group()
        while not stop.is_set():
            try:
                if await self.run_once() == 0:
                    await asyncio.sleep(0.05)
            except Exception:
                _log.exception("usage_consumer_iteration_failed")
                await asyncio.sleep(1.0)
