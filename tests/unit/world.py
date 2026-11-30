from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import pytest
from tests.fakes.memory_db import MemoryDb

from neuronix.core.clock import FrozenClock
from neuronix.models.ports import HubError, HubFile
from neuronix.models.service import ModelService, ModelServiceConfig
from neuronix.registry.adapters.memory import InMemoryArtifactStore
from neuronix.registry.domain import RegistrationInfo
from neuronix.security.domain import Principal, Role
from neuronix.security.service import AuthService

PEPPER = "pepper-for-tests-0123456789"
PART = 8  # bytes: tiny parts make multipart cheap to test


class RecordingRegistry:
    name = "recording"

    def __init__(self) -> None:
        self.calls: list[RegistrationInfo] = []
        self.fail = False

    async def on_version_registered(self, info: RegistrationInfo) -> dict[str, str] | None:
        if self.fail:
            raise RuntimeError("mlflow down")
        self.calls.append(info)
        return {"backend": "recording", "name": info.model_name, "version": "1"}


@dataclass
class FakeHub:
    files: dict[str, bytes] = field(default_factory=dict)
    sha: dict[str, str] = field(default_factory=dict)  # advertised lfs oid per path
    error: HubError | None = None
    sizes_lie: set[str] = field(default_factory=set)

    async def list_files(self, repo_id: str, revision: str) -> list[HubFile]:
        if self.error:
            raise self.error
        return [
            HubFile(p, len(d) + (1 if p in self.sizes_lie else 0), self.sha.get(p))
            for p, d in sorted(self.files.items())
        ]

    async def open_file(self, repo_id: str, revision: str, path: str) -> AsyncIterator[bytes]:
        data = self.files[path]
        for i in range(0, len(data), 4):
            yield data[i : i + 4]


@dataclass
class World:
    db: MemoryDb
    clock: FrozenClock
    store: InMemoryArtifactStore
    registry: RecordingRegistry
    auth: AuthService
    models: ModelService
    project_id: str
    admin: Principal
    dev: Principal
    viewer: Principal
    other_project_admin: Principal


async def _principal(auth: AuthService, admin: Principal, project_id: str, role: Role) -> Principal:
    created = await auth.create_api_key(
        admin, project_id=project_id, service_account=f"{role.value}-svc", role=role
    )
    return await auth.authenticate(f"Bearer {created.full_key}")


@pytest.fixture
async def world() -> World:
    db, clock = MemoryDb(), FrozenClock()
    store, registry = InMemoryArtifactStore(), RecordingRegistry()
    auth = AuthService(uow_factory=db.uow, pepper=PEPPER, env="test", clock=clock)
    boot = await auth.bootstrap_admin(project_slug="acme", project_name="Acme", admin_name="root")
    admin = await auth.authenticate(f"Bearer {boot.key.full_key}")
    other = await auth.bootstrap_admin(project_slug="other", project_name="Other", admin_name="o")
    other_pa = await _principal(auth, admin, other.project.id, Role.PROJECT_ADMIN)
    models = ModelService(
        uow_factory=db.uow,
        store=store,
        registry=registry,
        clock=clock,
        config=ModelServiceConfig(
            part_size_bytes=PART, upload_ttl_seconds=3600, registry_sync=True, job_max_attempts=3
        ),
    )
    return World(
        db=db,
        clock=clock,
        store=store,
        registry=registry,
        auth=auth,
        models=models,
        project_id=boot.project.id,
        admin=admin,
        dev=await _principal(auth, admin, boot.project.id, Role.DEVELOPER),
        viewer=await _principal(auth, admin, boot.project.id, Role.VIEWER),
        other_project_admin=other_pa,
    )
