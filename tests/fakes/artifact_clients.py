"""The *client* side of presigned uploads, so the contract suite can drive any store."""

from typing import Protocol

import httpx

from neuronix.registry.adapters.memory import InMemoryArtifactStore


class PresignedClient(Protocol):
    def put(self, url: str, data: bytes) -> str:
        """PUT data to a presigned URL and return the ETag (without quotes)."""
        ...


class MemoryClient:
    def __init__(self, store: InMemoryArtifactStore) -> None:
        self._store = store

    def put(self, url: str, data: bytes) -> str:
        # memory://bucket/key[?uploadId=..&partNumber=..]
        path, _, query = url.removeprefix("memory://").partition("?")
        key = path.partition("/")[2]
        params = dict(p.split("=") for p in query.split("&") if p)
        if "uploadId" in params:
            return self._store.client_put_part(params["uploadId"], int(params["partNumber"]), data)
        return self._store.client_put_object(key, data)


class HttpClient:
    """A real HTTP client, exactly what ``curl -T`` does against a presigned URL."""

    def put(self, url: str, data: bytes) -> str:
        response = httpx.put(url, content=data, timeout=120)
        response.raise_for_status()
        return response.headers.get("etag", "").strip('"')
