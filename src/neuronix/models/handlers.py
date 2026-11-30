"""Background job handlers of the models module (registered by ``bootstrap``)."""

from neuronix.models.ports import HubClient
from neuronix.models.service import (
    JOB_ARTIFACT_VERIFY,
    JOB_HUB_IMPORT,
    JOB_REGISTRY_SYNC,
    ModelService,
)
from neuronix.workers.domain import Job


class HubImportHandler:
    kind = JOB_HUB_IMPORT

    def __init__(self, service: ModelService, hub: HubClient) -> None:
        self._service = service
        self._hub = hub

    async def handle(self, job: Job) -> None:
        p = job.payload
        await self._service.run_hub_import(
            version_id=p["version_id"],
            repo_id=p["repo_id"],
            revision=p.get("revision", "main"),
            include=list(p.get("include", [])),
            hub=self._hub,
        )


class ArtifactVerifyHandler:
    kind = JOB_ARTIFACT_VERIFY

    def __init__(self, service: ModelService) -> None:
        self._service = service

    async def handle(self, job: Job) -> None:
        await self._service.verify_artifacts(job.payload["version_id"])


class RegistrySyncHandler:
    kind = JOB_REGISTRY_SYNC

    def __init__(self, service: ModelService) -> None:
        self._service = service

    async def handle(self, job: Job) -> None:
        await self._service.sync_registry(job.payload["version_id"])
