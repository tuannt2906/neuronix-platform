"""The controller driving the kubernetes adapter (against a fake API server)."""

from collections.abc import AsyncIterator
from dataclasses import replace

import httpx
import pytest
from tests.fakes.kube_api import FakeKubeApi
from tests.unit.clusters.test_kubernetes_render import FETCHER, profile
from tests.unit.world import World, seed_version

from neuronix.clusters.adapters.kubernetes import KubeApi, KubernetesClusterAdapter
from neuronix.clusters.catalog import ClusterCatalog
from neuronix.deployment.domain import Deployment, Timeouts
from neuronix.deployment.domain import DeploymentState as S
from neuronix.deployment.reconciler import DeploymentReconciler, RuntimeImageConfig
from neuronix.runtimes.domain import ImageRef

DEP = "dep_k"
NAME = "nx-dep-k"


class Factory:
    def __init__(self, adapter: KubernetesClusterAdapter) -> None:
        self.adapter = adapter

    def for_cluster(self, _profile: object) -> KubernetesClusterAdapter:
        return self.adapter


@pytest.fixture
async def setup(
    world: World,
) -> AsyncIterator[tuple[World, DeploymentReconciler, FakeKubeApi]]:
    seed_version(world)
    kube = FakeKubeApi()
    prof = profile()
    adapter = KubernetesClusterAdapter(
        prof,
        KubeApi(httpx.AsyncClient(transport=kube.transport(), base_url="https://k8s")),
        fetcher_image=FETCHER,
    )
    reconciler = DeploymentReconciler(
        uow_factory=world.db.uow,
        runtimes=world.runtimes,
        catalog=ClusterCatalog([prof]),
        factory=Factory(adapter),
        images={"vllm": RuntimeImageConfig(ImageRef("vllm/vllm-openai", "pinned"))},
        http=world.http,
        publisher=world.publisher,
        clock=world.clock,
    )
    world.db.deployments[DEP] = Deployment(
        id=DEP,
        project_id=world.project_id,
        slug="llama",
        model_version_id="ver_seed-model",
        cluster_id="rke2-a",
        engine="vllm",
        gpu_class="a100",
        gpus_per_replica=2,
        replicas=1,
        min_ready=1,
        engine_params={},
        timeouts=Timeouts(drain_seconds=5),
        state=S.PENDING,
        state_since=world.clock.now(),
        created_at=world.clock.now(),
    )
    yield world, reconciler, kube
    await adapter.aclose()


def state(w: World) -> Deployment:
    return w.db.deployments[DEP]


async def test_full_lifecycle_on_kubernetes(
    setup: tuple[World, DeploymentReconciler, FakeKubeApi],
) -> None:
    w, reconciler, kube = setup

    await reconciler.reconcile(DEP)
    assert state(w).state is S.SCHEDULING
    assert state(w).observed_generation == 1  # one apply: the fetcher is an init container
    manifest = kube.objects[f"/apis/apps/v1/namespaces/models/deployments/{NAME}"]
    pod = manifest["spec"]["template"]["spec"]
    assert pod["initContainers"][0]["name"] == "model-fetcher"
    assert pod["containers"][0]["resources"]["limits"] == {"nvidia.com/gpu": "2"}

    kube.add_pod(DEP, "p0", ip="10.2.0.5", ready=False, running=False, init_state={"running": {}})
    await reconciler.reconcile(DEP)
    assert state(w).state is S.SCHEDULING  # weights are downloading

    kube.pods.clear()
    kube.add_pod(DEP, "p0", ip="10.2.0.5", ready=True, running=True)
    await reconciler.reconcile(DEP)
    assert state(w).state is S.LOADING

    w.http.serve("http://10.2.0.5:8000", "llama")
    await reconciler.reconcile(DEP)
    assert state(w).state is S.READY
    [endpoint] = w.db.endpoints[DEP].values()
    assert endpoint.url == "http://10.2.0.5:8000"

    # delete: routing stops, the drain passes, then the objects are removed
    await w.deployments.delete(w.dev, DEP)
    await reconciler.reconcile(DEP)
    assert w.db.endpoints[DEP] == {}
    assert kube.objects
    w.clock.advance(6)
    await reconciler.reconcile(DEP)
    assert state(w).state is S.TERMINATED
    assert kube.objects == {}


async def test_a_crashing_engine_fails_the_deployment_with_the_kubernetes_reason(
    setup: tuple[World, DeploymentReconciler, FakeKubeApi],
) -> None:
    w, reconciler, kube = setup
    await reconciler.reconcile(DEP)
    kube.add_pod(
        DEP,
        "p0",
        ready=False,
        running=False,
        container_state={"waiting": {"reason": "CrashLoopBackOff"}},
        last_state={"terminated": {"exitCode": 137, "reason": "OOMKilled"}},
    )
    await reconciler.reconcile(DEP)
    assert (state(w).state, state(w).reason_code) == (S.FAILED, "OOMKilled")


async def test_a_pod_that_cannot_be_scheduled_times_out_with_its_message(
    setup: tuple[World, DeploymentReconciler, FakeKubeApi],
) -> None:
    w, reconciler, kube = setup
    w.db.deployments[DEP] = replace(state(w), timeouts=Timeouts(scheduling_seconds=60))
    await reconciler.reconcile(DEP)
    kube.add_pod(
        DEP,
        "p0",
        ready=False,
        running=False,
        node=None,
        conditions=[
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": "Unschedulable",
                "message": "0/3 nodes are available: 3 Insufficient nvidia.com/gpu",
            }
        ],
    )
    await reconciler.reconcile(DEP)
    assert state(w).state is S.SCHEDULING
    w.clock.advance(61)
    await reconciler.reconcile(DEP)
    assert (state(w).state, state(w).reason_code) == (S.FAILED, "Unschedulable")
    assert "Insufficient nvidia.com/gpu" in (state(w).message or "")


async def ready_on_generation_one(
    w: World, reconciler: DeploymentReconciler, kube: FakeKubeApi
) -> None:
    await reconciler.reconcile(DEP)
    kube.add_pod(DEP, "old", ip="10.2.0.5", ready=True, running=True, generation=1)
    w.http.serve("http://10.2.0.5:8000", "llama")
    await reconciler.reconcile(DEP)
    await reconciler.reconcile(DEP)
    assert state(w).state is S.READY
    assert state(w).serving_generation == 1
    # an update changes the engine parameters (a new pod template: generation 2)
    w.db.deployments[DEP] = replace(  # what DeploymentService.update does for a template change
        state(w),
        generation=2,
        state=S.PENDING,
        state_since=w.clock.now(),
        engine_params={"max_model_len": 2048},
    )
    await reconciler.reconcile(DEP)


async def test_a_crashing_new_pod_fails_the_rollout_while_the_old_pods_keep_serving(
    setup: tuple[World, DeploymentReconciler, FakeKubeApi],
) -> None:
    w, reconciler, kube = setup
    await ready_on_generation_one(w, reconciler, kube)
    kube.add_pod(
        DEP,
        "new",
        ready=False,
        running=False,
        generation=2,
        container_state={"waiting": {"reason": "CrashLoopBackOff"}},
        last_state={"terminated": {"exitCode": 1}},
    )
    for _ in range(3):
        await reconciler.reconcile(DEP)
    assert (state(w).state, state(w).reason_code) == (S.FAILED, "CrashLoop")
    assert state(w).serving_generation == 1  # generation 2 never served
    assert [e.url for e in w.db.endpoints[DEP].values()] == ["http://10.2.0.5:8000"]


async def test_a_slow_rollout_is_not_ready_until_the_new_pods_serve(
    setup: tuple[World, DeploymentReconciler, FakeKubeApi],
) -> None:
    w, reconciler, kube = setup
    await ready_on_generation_one(w, reconciler, kube)
    kube.add_pod(DEP, "new", ip="10.2.0.9", ready=False, running=True, generation=2)
    for _ in range(3):
        await reconciler.reconcile(DEP)
    assert state(w).state is S.LOADING  # the old pod is ready, but it is the old generation
    assert state(w).serving_generation == 1
    assert [e.url for e in w.db.endpoints[DEP].values()] == ["http://10.2.0.5:8000"]

    kube.pods.clear()  # the rollout completes: the old pod is gone, the new one is ready
    kube.add_pod(DEP, "new", ip="10.2.0.9", ready=True, running=True, generation=2)
    w.http.serve("http://10.2.0.9:8000", "llama")
    await reconciler.reconcile(DEP)
    assert state(w).state is S.READY
    assert state(w).serving_generation == 2
