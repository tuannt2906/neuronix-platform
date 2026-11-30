"""``clusters validate --connect``: reachability, permissions and GPU visibility of a profile."""

from tests.unit.clusters.test_kubernetes_render import profile

from neuronix.bootstrap.cluster_check import check_profile
from neuronix.clusters.adapters.fake import FakeClusterFactory
from neuronix.clusters.domain import GpuClassInventory


async def test_a_healthy_cluster_reports_gpu_inventory() -> None:
    factory = FakeClusterFactory()
    p = profile()
    factory.for_cluster(p).inventory = (
        GpuClassInventory("a100", total=16, nodes=2),
        GpuClassInventory("cpu-mock", total=None),
    )
    lines = await check_profile(p, factory)
    assert lines[0].startswith("OK")
    assert "reachable" in lines[0]
    assert any("a100" in line and "16" in line for line in lines)
    assert not any(line.startswith(("FAIL", "WARN")) for line in lines)


async def test_a_gpu_class_nobody_advertises_is_a_warning() -> None:
    factory = FakeClusterFactory()
    p = profile()
    factory.for_cluster(p).inventory = (GpuClassInventory("a100", total=0, nodes=0),)
    lines = await check_profile(p, factory)
    assert any(line.startswith("WARN") and "nvidia.com/gpu" in line for line in lines)


async def test_an_unreachable_cluster_fails() -> None:
    factory = FakeClusterFactory()
    p = profile()
    factory.for_cluster(p).unavailable = True
    [line] = await check_profile(p, factory)
    assert line.startswith("FAIL")


async def test_credential_problems_fail_with_a_message_not_a_traceback() -> None:
    from neuronix.clusters.factory import DefaultClusterFactory
    from neuronix.config.secrets import EnvFileSecretProvider

    p = profile(access={"mode": "kubeconfig", "credentialsRef": "env://MISSING_KUBECONFIG"})
    factory = DefaultClusterFactory(secrets=EnvFileSecretProvider({}))
    [line] = await check_profile(p, factory)
    assert line.startswith("FAIL")
    assert "MISSING_KUBECONFIG" in line
    await factory.aclose()
