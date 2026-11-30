"""Optional MLflow Model Registry mirror over its REST API (ADR-0006).

Endpoints used (MLflow REST 2.0): ``POST /api/2.0/mlflow/registered-models/create`` and
``POST /api/2.0/mlflow/model-versions/create`` with ``name`` and ``source`` as the minimum fields.
Verify against your MLflow version when enabling (docs/operations/server-verification.md).
MLflow failures never fail a user operation: the sync runs as a retried background job.
"""

import httpx

from neuronix.registry.domain import RegistrationInfo
from neuronix.registry.ports import RegistryError


class MlflowRegistryBackend:
    name = "mlflow"

    def __init__(
        self,
        *,
        tracking_uri: str,
        token: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = client or httpx.AsyncClient(
            base_url=tracking_uri.rstrip("/"), headers=headers, timeout=30.0
        )

    async def on_version_registered(self, info: RegistrationInfo) -> dict[str, str] | None:
        model_name = f"{info.project_slug}.{info.model_name}"
        tags = [{"key": k, "value": v} for k, v in sorted(info.tags.items())]
        try:
            created = await self._client.post(
                "/api/2.0/mlflow/registered-models/create", json={"name": model_name}
            )
            if created.status_code >= 400 and "RESOURCE_ALREADY_EXISTS" not in created.text:
                created.raise_for_status()
            response = await self._client.post(
                "/api/2.0/mlflow/model-versions/create",
                json={"name": model_name, "source": info.artifact_uri, "tags": tags},
            )
            response.raise_for_status()
            version = response.json()["model_version"]["version"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise RegistryError("MLflow registry request failed") from exc
        return {"backend": self.name, "name": model_name, "version": str(version)}

    async def aclose(self) -> None:
        await self._client.aclose()
