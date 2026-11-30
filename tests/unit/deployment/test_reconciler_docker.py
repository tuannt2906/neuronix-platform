"""The controller driving the real docker adapter (against a fake Docker engine).

The ``mock`` engine has no model weights, so it never exercises the fetch-then-start sequence that
every real engine goes through. This does: apply is *pending* while the fetcher runs, and the
controller must keep applying until the engine containers exist.
"""

from collections.abc import AsyncIterator

import httpx
import pytest
from tests.fakes.docker_engine import FakeDockerEngine
from tests.unit.world import World, seed_version

from neuronix.clusters.adapters.docker import DockerClusterAdapter, FetcherConfig
from neuronix.clusters.catalog import ClusterCatalog
from neuronix.clusters.profile import ClusterProfile
from neuronix.deployment.domain import Deployment, DeploymentState, Timeouts
from neuronix.deployment.reconciler import DeploymentReconciler, RuntimeImageConfig
from neuronix.runtimes.domain import ImageRef

S = DeploymentState
PROFILE = ClusterProfile.model_validate(
    {
        "apiVersion": "neuronix.io/v1alpha1",
        "kind": "ClusterProfile",
        "metadata": {"name": "dock"},
        "spec": {
            "adapter": "docker",
            "environment": "test",
            "gpuClasses": [{"name": "a100", "resourceName": "gpu", "memoryGiB": 80}],
        },
    }
)


class Factory:
    def __init__(self, adapter: DockerClusterAdapter) -> None:
        self.adapter = adapter

    def for_cluster(self, profile: ClusterProfile) -> DockerClusterAdapter:
        return self.adapter


@pytest.fixture
def engine() -> FakeDockerEngine:
    fake = FakeDockerEngine()
    fake.images.add("vllm/vllm-openai:pinned")
    return fake


@pytest.fixture
async def setup(
    world: World, engine: FakeDockerEngine
) -> AsyncIterator[tuple[World, DeploymentReconciler, Deployment]]:
    seed_version(world)
    adapter = DockerClusterAdapter(
        PROFILE,
        client=httpx.AsyncClient(transport=engine.transport(), base_url="http://docker"),
        probe_client=httpx.AsyncClient(transport=engine.probe_transport()),
        fetcher=FetcherConfig(ImageRef("neuronix", "dev"), {"S3_ACCESS_KEY": "k"}),
    )
    reconciler = DeploymentReconciler(
        uow_factory=world.db.uow,
        runtimes=world.runtimes,
        catalog=ClusterCatalog([PROFILE]),
        factory=Factory(adapter),
        images={"vllm": RuntimeImageConfig(ImageRef("vllm/vllm-openai", "pinned"))},
        http=world.http,
        publisher=world.publisher,
        clock=world.clock,
    )
    dep = Deployment(
        id="dep_v",
        project_id=world.project_id,
        slug="llama",
        model_version_id="ver_seed-model",
        cluster_id="dock",
        engine="vllm",
        gpu_class="a100",
        gpus_per_replica=1,
        replicas=1,
        min_ready=1,
        engine_params={},
        timeouts=Timeouts(),
        state=S.PENDING,
        state_since=world.clock.now(),
        created_at=world.clock.now(),
    )
    world.db.deployments[dep.id] = dep
    yield world, reconciler, dep
    await adapter.aclose()


def current(w: World) -> Deployment:
    return w.db.deployments["dep_v"]


async def test_weights_are_fetched_then_engines_start_and_the_model_becomes_ready(
    setup: tuple[World, DeploymentReconciler, Deployment], engine: FakeDockerEngine
) -> None:
    w, reconciler, _ = setup

    await reconciler.reconcile("dep_v")
    assert current(w).state is S.SCHEDULING
    assert current(w).observed_generation == 0  # the apply is not complete: weights are downloading
    assert engine.by_role("engine") == []
    [fetcher] = engine.by_role("fetcher")

    await reconciler.reconcile("dep_v")  # the fetcher is still running: keep applying, no new work
    assert engine.by_role("engine") == []
    assert len(engine.by_role("fetcher")) == 1

    engine.finish(fetcher["Name"].lstrip("/"), exit_code=0)
    await reconciler.reconcile("dep_v")
    [container] = engine.by_role("engine")
    assert container["HostConfig"]["Binds"] == ["nx-model-ver_seed-model:/models/ver_seed-model:ro"]
    assert current(w).observed_generation == 1  # now the generation counts as applied
    assert current(w).state is S.LOADING  # the engine container is running

    engine.healthy_hosts.add("nx-dep_v-0")
    w.http.serve("http://nx-dep_v-0:8000", "llama")
    await reconciler.reconcile("dep_v")
    assert current(w).state is S.READY


async def test_a_failed_fetch_fails_the_deployment_with_its_reason(
    setup: tuple[World, DeploymentReconciler, Deployment], engine: FakeDockerEngine
) -> None:
    w, reconciler, _ = setup
    await reconciler.reconcile("dep_v")
    engine.finish("nx-fetch-dep_v", exit_code=3)
    await reconciler.reconcile("dep_v")
    assert (current(w).state, current(w).reason_code) == (S.FAILED, "ArtifactFetchError")
    assert engine.by_role("engine") == []


async def test_a_long_download_is_not_a_scheduling_timeout(
    setup: tuple[World, DeploymentReconciler, Deployment], engine: FakeDockerEngine
) -> None:
    w, reconciler, _ = setup
    await reconciler.reconcile("dep_v")
    w.clock.advance(
        Timeouts().scheduling_seconds + 60
    )  # past the scheduling budget, within loading
    await reconciler.reconcile("dep_v")
    assert current(w).state is S.SCHEDULING
    w.clock.advance(Timeouts().loading_seconds)
    await reconciler.reconcile("dep_v")
    assert (current(w).state, current(w).reason_code) == (S.FAILED, "FetchingArtifact")


async def test_the_weights_download_survives_a_controller_restart(
    setup: tuple[World, DeploymentReconciler, Deployment], engine: FakeDockerEngine
) -> None:
    w, reconciler, _ = setup
    await reconciler.reconcile("dep_v")
    # a new controller process: nothing in memory, only the database and the Docker engine
    engine.finish("nx-fetch-dep_v", exit_code=0)
    await reconciler.resync_all()
    assert len(engine.by_role("engine")) == 1
    assert current(w).observed_generation == 1
