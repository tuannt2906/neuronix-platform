"""Ports of the models module."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Protocol, Self

from neuronix.models.domain import Approval, Model, ModelVersion, UploadSession
from neuronix.security.ports import AuditRepository, ProjectRepository


class ModelRepository(Protocol):
    async def add(self, model: Model) -> None: ...
    async def get(self, model_id: str) -> Model | None: ...
    async def get_active_by_name(self, project_id: str, name: str) -> Model | None: ...
    async def list(
        self,
        *,
        project_id: str | None,
        task: str | None,
        name: str | None,
        include_archived: bool,
        limit: int,
        after_id: str | None,
    ) -> list[Model]: ...
    async def archive(self, model_id: str, now: datetime) -> None: ...


class VersionRepository(Protocol):
    async def add(self, version: ModelVersion) -> None: ...
    async def get(self, model_id: str, version: str) -> ModelVersion | None: ...
    async def get_by_id(self, version_id: str) -> ModelVersion | None: ...
    async def list_for_model(self, model_id: str) -> list[ModelVersion]: ...
    async def update(self, version: ModelVersion) -> None: ...
    async def in_use(self, version_ids: list[str]) -> list[str]:
        """Which of these versions are referenced by a non-terminated deployment."""
        ...

    async def get_approval(self, version_id: str, environment: str) -> Approval | None: ...
    async def set_approval(self, approval: Approval) -> None: ...
    async def list_approvals(self, version_id: str) -> list[Approval]: ...


class UploadRepository(Protocol):
    async def add(self, session: UploadSession) -> None: ...
    async def get(self, upload_id: str) -> UploadSession | None: ...
    async def update(self, session: UploadSession) -> None: ...
    async def list_open_for_version(self, version_id: str) -> list[UploadSession]: ...


class JobEnqueuer(Protocol):
    async def enqueue(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        now: datetime,
        max_attempts: int,
        run_after: datetime | None = None,
    ) -> object: ...


class ModelsUnitOfWork(Protocol):
    @property
    def models(self) -> ModelRepository: ...
    @property
    def versions(self) -> VersionRepository: ...
    @property
    def uploads(self) -> UploadRepository: ...
    @property
    def projects(self) -> ProjectRepository: ...
    @property
    def audit(self) -> AuditRepository: ...
    @property
    def jobs(self) -> JobEnqueuer: ...

    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


@dataclass(frozen=True, slots=True)
class HubFile:
    path: str
    size: int
    sha256: str | None  # from LFS metadata when the hub provides it


class HubError(Exception):
    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class HubClient(Protocol):
    """Hugging Face-compatible model hub."""

    async def list_files(self, repo_id: str, revision: str) -> list[HubFile]: ...

    def open_file(self, repo_id: str, revision: str, path: str) -> AsyncIterator[bytes]: ...
