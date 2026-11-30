"""Cluster adapters: the docker adapter against a fake Docker Engine, plus a contract test shared
with the fake adapter (what the controller relies on, whatever the backend)."""

import dataclasses
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from tests.fakes.docker_engine import FakeDockerEngine

from neuronix.clusters.adapters.docker import DockerClusterAdapter, FetcherConfig
from neuronix.clusters.adapters.fake import FakeClusterAdapter
from neuronix.clusters.domain import ApplyError, ClusterUnavailable, Reason, WorkloadRef
from neuronix.clusters.ports import ClusterAdapter
from neuronix.clusters.profile import ClusterProfile
from neuronix.runtimes.domain import (
    ImageRef,
    ModelInfo,
    ModelSource,
    ResourceSpec,
    WorkloadRequest,
    WorkloadSpec,
)
from neuronix.runtimes.mock.adapter import MockParams, MockRuntimeAdapter


def profile(**docker: object) -> ClusterProfile:
    return ClusterProfile.model_validate(
        {
            "apiVersion": "neuronix.io/v1alpha1",
            "kind": "ClusterProfile",
            "metadata": {"name": "dev"},
            "spec": {
                "adapter": "docker",
                "environment": "development",
                "docker": {"network": "neuronix_default", "endpointMode": "network", **docker},
                "gpuClasses": [{"name": "cpu-mock", "resourceName": "none", "memoryGiB": 1}],
            },
        }
    )


def spec(
    *, generation: int = 1, replicas: int = 2, gpus: int = 0, source: bool = False
) -> WorkloadSpec:
    built = MockRuntimeAdapter().build_workload(
        WorkloadRequest(
            deployment_id="dep_1",
            slug="chat",
            generation=generation,
            served_name="chat",
            replicas=replicas,
            resources=ResourceSpec("cpu-mock", gpus),
            params=MockParams(),
            model=ModelInfo("ver_1", "chat", "s3://b/models/p/m/1/", "sha256:abc"),
            image=ImageRef("neuronix", "dev"),
        )
    )
    if source:
        built = dataclasses.replace(
            built,
            model_source=ModelSource(
                "ver_1", "s3://b/models/p/m/1/", "/models/ver_1", "sha256:abc"
            ),
        )
    return built


REF = WorkloadRef("dep_1", "chat", "dev")
FETCHER = FetcherConfig(ImageRef("neuronix", "dev"), {"S3_ACCESS_KEY": "k"})


@pytest.fixture
def engine() -> FakeDockerEngine:
    return FakeDockerEngine()


@pytest.fixture
async def docker(engine: FakeDockerEngine) -> AsyncIterator[DockerClusterAdapter]:
    adapter = DockerClusterAdapter(
        profile(),
        client=httpx.AsyncClient(transport=engine.transport(), base_url="http://docker"),
        probe_client=httpx.AsyncClient(transport=engine.probe_transport()),
        fetcher=FETCHER,
    )
    yield adapter
    await adapter.aclose()


# ------------------------------------------------------------------------- apply
async def test_apply_creates_one_labelled_container_per_replica(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    result = await docker.apply(spec(), REF)
    assert (result.created, result.changed) == (True, True)
    engines = sorted(engine.by_role("engine"), key=lambda c: c["Name"])
    assert [c["Name"] for c in engines] == ["/nx-dep_1-0", "/nx-dep_1-1"]
    first = engines[0]
    assert first["Labels"]["neuronix.io/generation"] == "1"
    assert first["Labels"]["neuronix.io/cluster"] == "dev"
    assert first["Labels"]["app.kubernetes.io/managed-by"] == "neuronix"
    assert first["HostConfig"]["NetworkMode"] == "neuronix_default"
    assert "DeviceRequests" not in first["HostConfig"]
    assert first["HostConfig"]["RestartPolicy"] == {"Name": "no"}
    assert first["Config"]["Cmd"] == ["mock-runtime"]
    assert "MOCK_SERVED_MODEL=chat" in first["Config"]["Env"]
    assert first["State"]["Running"] is True
    assert "neuronix_default" in engine.networks


async def test_apply_is_idempotent_and_replaces_on_a_new_generation(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    await docker.apply(spec(), REF)
    ids = {c["Id"] for c in engine.by_role("engine")}
    again = await docker.apply(spec(), REF)
    assert (again.created, again.changed) == (False, False)
    assert {c["Id"] for c in engine.by_role("engine")} == ids

    bumped = await docker.apply(spec(generation=2), REF)
    assert bumped.changed is True
    assert {c["Labels"]["neuronix.io/generation"] for c in engine.by_role("engine")} == {"2"}
    assert {c["Id"] for c in engine.by_role("engine")}.isdisjoint(ids)


async def test_scaling_down_removes_the_surplus_replicas(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    await docker.apply(spec(replicas=3), REF)
    await docker.apply(spec(replicas=1), REF)
    assert [c["Name"] for c in engine.by_role("engine")] == ["/nx-dep_1-0"]


async def test_gpu_requests_use_device_requests(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    await docker.apply(spec(replicas=1, gpus=2), REF)
    [c] = engine.by_role("engine")
    assert c["HostConfig"]["DeviceRequests"] == [
        {"Driver": "", "Count": 2, "Capabilities": [["gpu"]]}
    ]


async def test_image_is_pulled_when_missing_and_pull_errors_are_reported(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    engine.images.clear()
    await docker.apply(spec(replicas=1), REF)
    assert "neuronix:dev" in engine.images

    engine.images.clear()
    engine.pull_error = "pull access denied"
    await docker.delete(REF)
    with pytest.raises(ApplyError) as exc:
        await docker.apply(spec(replicas=1), REF)
    assert exc.value.reason is Reason.IMAGE_PULL_ERROR
    assert "pull access denied" in exc.value.message


async def test_a_leftover_container_with_the_same_name_is_replaced(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    await docker.apply(spec(replicas=1), REF)
    [old] = engine.by_role("engine")
    # the label no longer matches the deployment filter, but the name is still taken
    old["Labels"] = {**old["Labels"], "neuronix.io/role": "orphan"}
    await docker.apply(spec(replicas=1), REF)
    assert len(engine.by_role("engine")) == 1


# ---------------------------------------------------------------- model fetching
async def test_weights_are_fetched_first_then_engines_start(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    first = await docker.apply(spec(source=True), REF)
    assert (first.created, first.changed, first.pending) == (False, False, True)  # still fetching
    [fetcher] = engine.by_role("fetcher")
    assert fetcher["Config"]["Cmd"][:3] == ["model-fetch", "s3://b/models/p/m/1/", "/models"]
    assert "S3_ACCESS_KEY=k" in fetcher["Config"]["Env"]
    assert "nx-model-ver_1" in engine.volumes
    assert engine.by_role("engine") == []

    obs = await docker.observe(REF)
    assert obs.has(Reason.FETCHING_ARTIFACT)

    assert (await docker.apply(spec(source=True), REF)).pending  # fetcher still running
    assert engine.by_role("engine") == []

    engine.finish(fetcher["Name"].lstrip("/"), exit_code=0)
    done = await docker.apply(spec(source=True), REF)
    assert (done.pending, done.created) == (False, True)
    engines = engine.by_role("engine")
    assert len(engines) == 2
    assert engines[0]["HostConfig"]["Binds"] == ["nx-model-ver_1:/models/ver_1:ro"]


async def test_a_failed_fetch_is_surfaced_as_a_condition(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    await docker.apply(spec(source=True), REF)
    engine.finish("nx-fetch-dep_1", exit_code=3)
    obs = await docker.observe(REF)
    assert obs.has(Reason.ARTIFACT_FETCH_ERROR)
    assert obs.exists is True


async def test_weights_without_a_configured_fetcher_are_an_apply_error(
    engine: FakeDockerEngine,
) -> None:
    adapter = DockerClusterAdapter(
        profile(),
        client=httpx.AsyncClient(transport=engine.transport(), base_url="http://docker"),
        probe_client=httpx.AsyncClient(transport=engine.probe_transport()),
    )
    with pytest.raises(ApplyError):
        await adapter.apply(spec(source=True), REF)
    await adapter.aclose()


# ----------------------------------------------------------------------- observe
async def test_observe_counts_running_ready_and_reports_crashes(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    assert (await docker.observe(REF)).exists is False
    await docker.apply(spec(), REF)
    obs = await docker.observe(REF)
    assert (obs.exists, obs.desired_replicas, obs.scheduled, obs.running, obs.ready) == (
        True,
        2,
        2,
        2,
        0,
    )
    assert obs.generation_applied == 1

    engine.healthy_hosts.add("nx-dep_1-0")
    assert (await docker.observe(REF)).ready == 1

    engine.finish("nx-dep_1-1", exit_code=1)
    obs = await docker.observe(REF)
    assert obs.running == 1
    assert obs.has(Reason.CRASH_LOOP)

    engine.finish("nx-dep_1-1", exit_code=137, oom=True)
    assert (await docker.observe(REF)).has(Reason.OOM_KILLED)


async def test_endpoints_are_the_ready_replicas_by_container_name(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    await docker.apply(spec(), REF)
    assert await docker.endpoints(REF) == []
    engine.healthy_hosts.add("nx-dep_1-1")
    [address] = await docker.endpoints(REF)
    assert (address.replica, address.url) == ("nx-dep_1-1", "http://nx-dep_1-1:8000")


async def test_host_port_mode_publishes_on_loopback(engine: FakeDockerEngine) -> None:
    adapter = DockerClusterAdapter(
        profile(network=None, endpointMode="host-port"),
        client=httpx.AsyncClient(transport=engine.transport(), base_url="http://docker"),
        probe_client=httpx.AsyncClient(transport=engine.probe_transport()),
    )
    await adapter.apply(spec(replicas=1), REF)
    [c] = engine.by_role("engine")
    assert c["HostConfig"]["PortBindings"] == {
        "8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]
    }
    engine.healthy_hosts.add("127.0.0.1")
    [address] = await adapter.endpoints(REF)
    assert address.url.startswith("http://127.0.0.1:4")
    await adapter.aclose()


# -------------------------------------------------------------- delete and listing
async def test_delete_removes_everything_of_the_deployment_and_nothing_else(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    await docker.apply(spec(), REF)
    other = WorkloadRef("dep_2", "other", "dev")
    await docker.apply(dataclasses.replace(spec(), deployment_id="dep_2", name="other"), other)
    assert {r.deployment_id for r in await docker.list_managed()} == {"dep_1", "dep_2"}

    assert (await docker.delete(REF)).already_absent is False
    assert (await docker.delete(REF)).already_absent is True
    assert {r.deployment_id for r in await docker.list_managed()} == {"dep_2"}
    assert (await docker.observe(REF)).exists is False


async def test_gpu_inventory_reports_allocation_without_pretending_to_know_the_total(
    docker: DockerClusterAdapter,
) -> None:
    await docker.apply(spec(replicas=1, gpus=1), REF)
    [cls] = (await docker.gpu_inventory()).classes
    assert (cls.name, cls.total, cls.allocated) == ("cpu-mock", None, 1)


# ---------------------------------------------------------------------- availability
async def test_an_unreachable_engine_is_cluster_unavailable_not_a_workload_failure(
    docker: DockerClusterAdapter, engine: FakeDockerEngine
) -> None:
    engine.down = True
    assert (await docker.check_connectivity()).reachable is False
    for call in (
        lambda: docker.observe(REF),
        lambda: docker.apply(spec(), REF),
        lambda: docker.delete(REF),
        lambda: docker.endpoints(REF),
    ):
        with pytest.raises(ClusterUnavailable):
            await call()
    engine.down = False
    health = await docker.check_connectivity()
    assert (health.reachable, health.version) == (True, "27.0.0")


# -------------------------------------------------------------------------- contract
def _docker_adapter() -> tuple[ClusterAdapter, Callable[[str], None]]:
    engine = FakeDockerEngine()
    adapter = DockerClusterAdapter(
        profile(),
        client=httpx.AsyncClient(transport=engine.transport(), base_url="http://docker"),
        probe_client=httpx.AsyncClient(transport=engine.probe_transport()),
    )
    return adapter, lambda name: engine.healthy_hosts.add(name)


def _fake_adapter() -> tuple[ClusterAdapter, Callable[[str], None]]:
    adapter = FakeClusterAdapter(profile())
    return adapter, lambda name: adapter.run("dep_1", scheduled=2, running=2, ready=2)


def _kube_adapter() -> tuple[ClusterAdapter, Callable[[str], None]]:
    from tests.fakes.kube_api import FakeKubeApi
    from tests.unit.clusters.test_kubernetes_render import FETCHER
    from tests.unit.clusters.test_kubernetes_render import profile as kube_profile

    from neuronix.clusters.adapters.kubernetes import KubeApi, KubernetesClusterAdapter

    kube = FakeKubeApi()
    adapter = KubernetesClusterAdapter(
        kube_profile(),
        KubeApi(httpx.AsyncClient(transport=kube.transport(), base_url="https://k8s")),
        fetcher_image=FETCHER,
    )
    ips = iter(range(1, 250))
    return adapter, lambda name: kube.add_pod("dep_1", name, ip=f"10.0.0.{next(ips)}")


@pytest.fixture(
    params=[_docker_adapter, _fake_adapter, _kube_adapter], ids=["docker", "fake", "kubernetes"]
)
def contract(request: pytest.FixtureRequest) -> tuple[ClusterAdapter, Callable[[str], None]]:
    return request.param()  # type: ignore[no-any-return]


async def test_contract_apply_observe_endpoints_delete(
    contract: tuple[ClusterAdapter, Callable[[str], None]],
) -> None:
    adapter, make_ready = contract
    assert (await adapter.observe(REF)).exists is False
    assert await adapter.endpoints(REF) == []

    assert (await adapter.apply(spec(), REF)).created is True
    assert (await adapter.apply(spec(), REF)).changed is False  # idempotent
    obs = await adapter.observe(REF)
    assert (obs.exists, obs.desired_replicas) == (True, 2)

    make_ready("nx-dep_1-0")
    make_ready("nx-dep_1-1")
    addresses = await adapter.endpoints(REF)
    assert all(a.url.startswith("http://") and not a.url.endswith("/") for a in addresses)
    assert (await adapter.observe(REF)).ready >= 1

    assert [r.deployment_id for r in await adapter.list_managed()] == ["dep_1"]
    assert (await adapter.delete(REF)).already_absent is False
    assert (await adapter.delete(REF)).already_absent is True
    assert (await adapter.observe(REF)).exists is False
    assert (await adapter.check_connectivity()).reachable is True
    await adapter.aclose()
