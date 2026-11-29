"""Cursor pagination primitives shared by the management API."""

import base64
import binascii
import json
from collections.abc import Mapping
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

from neuronix.core.errors import InvalidRequestError

T = TypeVar("T")


class PageParams(BaseModel):
    limit: int = Field(default=50, ge=1, le=200)
    cursor: str | None = None


class Page(BaseModel, Generic[T]):  # noqa: UP046 - explicit Generic keeps pydantic behaviour obvious
    items: list[T]
    next_cursor: str | None = None


def encode_cursor(values: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(values), separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> dict[str, Any]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise InvalidRequestError("Invalid pagination cursor") from exc
    if not isinstance(decoded, dict):
        raise InvalidRequestError("Invalid pagination cursor")
    return decoded
