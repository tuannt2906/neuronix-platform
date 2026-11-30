"""Hugging Face-compatible hub client.

Uses ``GET /api/models/{repo}/tree/{revision}?recursive=true`` (paginated through ``Link`` headers)
to list files and ``GET /{repo}/resolve/{revision}/{path}`` to download. The listing endpoint is
documented; the ``lfs.oid`` / ``size`` fields and the resolve URL are used as commonly deployed
and are listed in docs/operations/server-verification.md. Authentication is a bearer token.
"""

from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

import httpx

from neuronix.models.ports import HubError, HubFile

_CHUNK = 1024 * 1024


def _raise_for(response: httpx.Response, what: str) -> None:
    status = response.status_code
    if status < 400:
        return
    if status in (401, 403):
        raise HubError(f"hub refused access to {what}", retryable=False)
    if status == 404:
        raise HubError(f"{what} not found on the hub", retryable=False)
    raise HubError(f"hub error {status} for {what}", retryable=status == 429 or status >= 500)


class HuggingFaceHub:
    def __init__(
        self,
        *,
        endpoint_url: str,
        token: str | None = None,
        timeout: float = 60.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        # The token is attached per request, so it also applies to an injected client.
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = client or httpx.AsyncClient(
            base_url=endpoint_url.rstrip("/"),
            timeout=httpx.Timeout(timeout, read=timeout),
            follow_redirects=True,
        )

    async def list_files(self, repo_id: str, revision: str) -> list[HubFile]:
        url: str | None = f"/api/models/{repo_id}/tree/{quote(revision, safe='')}"
        params: dict[str, str] | None = {"recursive": "true"}
        files: list[HubFile] = []
        try:
            while url:
                response = await self._client.get(url, params=params, headers=self._headers)
                _raise_for(response, f"repository {repo_id!r}")
                payload = response.json()
                if not isinstance(payload, list):
                    raise ValueError("expected a JSON list")
                for entry in payload:
                    if isinstance(entry, dict) and entry.get("type") == "file":
                        files.append(_to_file(entry))
                next_link = response.links.get("next", {}).get("url")
                url, params = (next_link, None) if next_link else (None, None)
        except httpx.HTTPError as exc:
            raise HubError("hub is unreachable", retryable=True) from exc
        except (ValueError, TypeError, KeyError) as exc:
            raise HubError("unexpected response from the hub", retryable=False) from exc
        return files

    async def open_file(self, repo_id: str, revision: str, path: str) -> AsyncIterator[bytes]:
        url = f"/{repo_id}/resolve/{quote(revision, safe='')}/{quote(path)}"
        try:
            async with self._client.stream("GET", url, headers=self._headers) as response:
                if response.status_code >= 400:
                    await response.aread()
                _raise_for(response, f"file {path!r}")
                async for chunk in response.aiter_bytes(_CHUNK):
                    yield chunk
        except httpx.HTTPError as exc:
            raise HubError("hub download interrupted", retryable=True) from exc

    async def aclose(self) -> None:
        await self._client.aclose()


class DisabledHub:
    """Stands in when no hub endpoint is configured: imports fail permanently and clearly."""

    async def list_files(self, repo_id: str, revision: str) -> list[HubFile]:
        raise HubError("hub import is not configured (set hub.endpoint_url)", retryable=False)

    async def open_file(self, repo_id: str, revision: str, path: str) -> AsyncIterator[bytes]:
        raise HubError("hub import is not configured (set hub.endpoint_url)", retryable=False)
        yield b""  # pragma: no cover - makes this an async generator like the real client


def _to_file(entry: dict[str, Any]) -> HubFile:
    lfs = entry.get("lfs") or {}
    oid = lfs.get("oid")
    sha = str(oid).removeprefix("sha256:").lower() if oid else None
    size = int(lfs.get("size") or entry.get("size") or 0)
    return HubFile(path=str(entry["path"]), size=size, sha256=sha)
