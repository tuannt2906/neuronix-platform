"""Prefixed ULID identifiers, e.g. ``prj_01J8Z3...``.

ULIDs sort by creation time, are URL-safe and need no coordination between processes.
The prefix makes an ID self-describing in logs and API payloads.
"""

import os
import re
import threading
import time
from typing import Final, NewType

_CROCKFORD: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_PREFIX_RE: Final = re.compile(r"^[a-z]{2,5}$")

ProjectId = NewType("ProjectId", str)
PrincipalId = NewType("PrincipalId", str)
ApiKeyId = NewType("ApiKeyId", str)

PREFIX_PROJECT: Final = "prj"
PREFIX_PRINCIPAL: Final = "prn"
PREFIX_API_KEY: Final = "key"


def _encode(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


_lock = threading.Lock()
_last_ms = -1
_last_rand = 0


def new_ulid(*, now_ms: int | None = None, randomness: bytes | None = None) -> str:
    """Return a 26-character ULID.

    ``now_ms`` and ``randomness`` exist for deterministic tests. Without them the generator is
    *monotonic*: IDs created in the same millisecond still sort in creation order (the random
    part is incremented), so cursor pagination over ``id`` follows creation order.
    """
    global _last_ms, _last_rand
    if randomness is not None or now_ms is not None:
        timestamp = int(time.time() * 1000) if now_ms is None else now_ms
        if not 0 <= timestamp < 1 << 48:
            raise ValueError("timestamp out of ULID range")
        rand = os.urandom(10) if randomness is None else randomness
        if len(rand) != 10:
            raise ValueError("ULID randomness must be exactly 10 bytes")
        return _encode(timestamp, 10) + _encode(int.from_bytes(rand, "big"), 16)
    with _lock:
        timestamp = int(time.time() * 1000)
        if timestamp <= _last_ms:  # same millisecond (or the clock stepped back)
            timestamp = _last_ms
            _last_rand += 1
            if _last_rand >= 1 << 80:  # practically unreachable; roll to the next millisecond
                timestamp += 1
                _last_rand = int.from_bytes(os.urandom(10), "big") >> 1
        else:
            _last_rand = int.from_bytes(os.urandom(10), "big") >> 1  # headroom to increment
        _last_ms = timestamp
        return _encode(timestamp, 10) + _encode(_last_rand, 16)


def new_id(prefix: str) -> str:
    """Return ``<prefix>_<ULID>``. The prefix is 2-5 lowercase letters."""
    if not _PREFIX_RE.match(prefix):
        raise ValueError(f"invalid id prefix: {prefix!r}")
    return f"{prefix}_{new_ulid()}"


def new_request_id() -> str:
    return new_id("req")
