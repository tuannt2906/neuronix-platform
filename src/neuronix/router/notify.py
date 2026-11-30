"""Endpoint change notifications over Redis pub/sub (best effort; gateways also poll)."""

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

from neuronix.core.logging import get_logger

_log = get_logger(__name__)
CHANNEL = "neuronix:endpoints"


class RedisEndpointNotifier:
    def __init__(self, redis: Any, *, channel: str = CHANNEL) -> None:
        self._r = redis
        self._channel = channel

    async def publish(self, deployment_ids: list[str]) -> None:
        try:
            await self._r.publish(self._channel, ",".join(deployment_ids))
        except Exception:
            _log.warning("endpoint_notification_failed")  # the gateways' periodic refresh covers it

    async def listen(self, on_change: Callable[[], None], stop: asyncio.Event) -> None:
        """Call ``on_change`` for each notification until ``stop`` is set; reconnects on errors."""
        while not stop.is_set():
            pubsub = self._r.pubsub()
            try:
                await pubsub.subscribe(self._channel)
                while not stop.is_set():
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if message:
                        on_change()
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.warning("endpoint_listener_reconnecting")
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(2):
                        await stop.wait()
            finally:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()


class NullNotifier:
    async def publish(self, deployment_ids: list[str]) -> None:
        return None
