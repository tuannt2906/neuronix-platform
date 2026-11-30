"""HTTP access for readiness checks (the production ServingHttp)."""

import httpx

from neuronix.runtimes.domain import HttpResult


class HttpxServingHttp:
    def __init__(self, client: httpx.AsyncClient | None = None, timeout: float = 5.0) -> None:
        self._client = client or httpx.AsyncClient(timeout=timeout)

    async def get(self, url: str, *, timeout_seconds: float = 5.0) -> HttpResult:
        response = await self._client.get(url, timeout=timeout_seconds)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return HttpResult(response.status_code, payload)

    async def aclose(self) -> None:
        await self._client.aclose()
