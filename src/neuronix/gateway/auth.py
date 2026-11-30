"""Gateway authentication: the AuthService behind a short in-memory cache.

Verifying a key costs three database reads; at inference rates that is wasteful. Entries live for
``ttl_seconds``, so a revoked key keeps working for at most that long (documented trade-off;
Phase 5 adds Redis-based invalidation).
"""

import hashlib
import time
from collections.abc import Callable
from typing import Protocol

from neuronix.security.domain import Principal

_MAX_ENTRIES = 10_000


class Authenticator(Protocol):
    async def authenticate(self, authorization: str | None) -> Principal: ...


class CachedAuthenticator:
    def __init__(
        self, inner: Authenticator, *, ttl_seconds: float, now: Callable[[], float] = time.monotonic
    ) -> None:
        self._inner = inner
        self._ttl = ttl_seconds
        self._now = now
        self._cache: dict[str, tuple[float, Principal]] = {}

    async def authenticate(self, authorization: str | None) -> Principal:
        if self._ttl <= 0 or not authorization:
            return await self._inner.authenticate(authorization)
        key = hashlib.sha256(authorization.encode()).hexdigest()  # never keep the raw token
        hit = self._cache.get(key)
        if hit is not None and hit[0] > self._now():
            return hit[1]
        principal = await self._inner.authenticate(authorization)  # failures are not cached
        if len(self._cache) >= _MAX_ENTRIES:
            self._cache.clear()
        self._cache[key] = (self._now() + self._ttl, principal)
        return principal

    def invalidate_all(self) -> None:
        self._cache.clear()
