from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import pytest
from tests.fakes.memory_db import MemoryDb

from neuronix.api.deps import ApiServices
from neuronix.clusters.adapters.fake import FakeClusterAdapter, FakeClusterFactory
from neuronix.clusters.catalog import ClusterCatalog
from neuronix.clusters.profile import ClusterProfile
from neuronix.core.clock import FrozenClock
from neuronix.deployment.clusters import ClusterService
from neuronix.deployment.reconciler import DeploymentReconciler, RuntimeImageConfig
from neuronix.deployment.service import DeploymentService
from neuronix.models.domain import Model, ModelVersion, Task, VersionSource, VersionStatus
from neuronix.models.ports import HubError, HubFile
from neuronix.models.service import ModelService, ModelServiceConfig
from neuronix.registry.adapters.memory import InMemoryArtifactStore
from neuronix.registry.domain import RegistrationInfo
from neuronix.router.aliases import AliasService
from neuronix.router.usage import UsageService
from neuronix.runtimes.domain import HttpResult, ImageRef
from neuronix.runtimes.registry import RuntimeRegistry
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


PROFILE = {
    "apiVersion": "neuronix.io/v1alpha1",
    "kind": "ClusterProfile",
    "metadata": {"name": "test-cluster"},
    "spec": {
        "adapter": "fake",
        "environment": "test",
        "gpuClasses": [
            {"name": "cpu-mock", "resourceName": "none", "memoryGiB": 1},
            {
                "name": "a100",
                "resourceName": "nvidia.com/gpu",
                "memoryGiB": 80,
                "maxGpusPerReplica": 4,
            },
        ],
        "limits": {"maxReplicasPerDeployment": 3, "maxConcurrentDeployments": 4},
    },
}


class FakeServingHttp:
    """``GET /v1/models`` answers with whatever ``models`` says for that base URL."""

    def __init__(self) -> None:
        self.models: dict[str, list[str]] = {}
        self.down: set[str] = set()

    def serve(self, base_url: str, *names: str) -> None:
        self.models[base_url] = list(names)

    async def get(self, url: str, *, timeout_seconds: float = 5.0) -> HttpResult:
        base = url.removesuffix("/v1/models")
        if base in self.down:
            raise ConnectionError("down")
        if base not in self.models:
            return HttpResult(503)
        return HttpResult(200, {"data": [{"id": n} for n in self.models[base]]})


class RecordingPublisher:
    def __init__(self) -> None:
        self.published: list[list[str]] = []

    async def publish(self, deployment_ids: list[str]) -> None:
        self.published.append(deployment_ids)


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
    catalog: ClusterCatalog
    factory: FakeClusterFactory
    http: FakeServingHttp
    publisher: RecordingPublisher
    runtimes: RuntimeRegistry
    deployments: DeploymentService
    aliases: AliasService
    clusters: ClusterService
    usage: UsageService
    reconciler: DeploymentReconciler

    @property
    def cluster(self) -> FakeClusterAdapter:
        return self.factory["test-cluster"]

    @property
    def api_services(self) -> ApiServices:
        return ApiServices(
            auth=self.auth,
            models=self.models,
            deployments=self.deployments,
            aliases=self.aliases,
            clusters=self.clusters,
            usage=self.usage,
            runtimes=self.runtimes,
            configured_engines=frozenset({"mock", "vllm"}),
        )


async def _principal(auth: AuthService, admin: Principal, project_id: str, role: Role) -> Principal:
    created = await auth.create_api_key(
        admin, project_id=project_id, service_account=f"{role.value}-svc", role=role
    )
    return await auth.authenticate(f"Bearer {created.full_key}")


def seed_version(world: World, *, name: str = "seed-model", gib: float = 0.5) -> ModelVersion:
    """A READY model version, inserted directly (upload flows are tested elsewhere)."""
    model = Model(
        id=f"mdl_{name}",
        project_id=world.project_id,
        name=name,
        task=Task.CHAT,
        created_at=world.clock.now(),
    )
    version = ModelVersion(
        id=f"ver_{name}",
        model_id=model.id,
        version="1",
        status=VersionStatus.READY,
        source=VersionSource.UPLOAD,
        created_at=world.clock.now(),
        artifact_uri=f"s3://b/models/acme/{name}/1/",
        artifact_digest="sha256:abc",
        context_length=8192,
        required_gpu_memory_gib=gib,
    )
    world.db.models[model.id], world.db.versions[version.id] = model, version
    return version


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
    profile = ClusterProfile.model_validate(PROFILE)
    catalog = ClusterCatalog([profile])
    factory, http, publisher = FakeClusterFactory(), FakeServingHttp(), RecordingPublisher()
    factory.for_cluster(profile)
    runtimes = RuntimeRegistry()
    configured = frozenset({"mock", "vllm"})
    images = {
        "mock": RuntimeImageConfig(ImageRef("neuronix", "dev"), ("neuronix", "mock-runtime")),
        "vllm": RuntimeImageConfig(ImageRef("vllm/vllm-openai", "pinned")),
    }
    reconciler = DeploymentReconciler(
        uow_factory=db.uow,
        runtimes=runtimes,
        catalog=catalog,
        factory=factory,
        images=images,
        http=http,
        publisher=publisher,
        clock=clock,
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
        catalog=catalog,
        factory=factory,
        http=http,
        publisher=publisher,
        runtimes=runtimes,
        deployments=DeploymentService(
            uow_factory=db.uow,
            runtimes=runtimes,
            catalog=catalog,
            configured_engines=configured,
            clock=clock,
        ),
        aliases=AliasService(uow_factory=db.uow, clock=clock),
        clusters=ClusterService(uow_factory=db.uow, catalog=catalog),
        usage=UsageService(uow_factory=db.uow, clock=clock),
        reconciler=reconciler,
    )
