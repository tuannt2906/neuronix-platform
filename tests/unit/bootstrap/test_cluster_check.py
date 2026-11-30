"""``clusters validate --connect``: reachability, permissions and GPU visibility of a profile."""

import pytest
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


async def test_the_gateway_collects_upstream_tokens_only_for_remote_clusters(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import yaml

    from neuronix.bootstrap.container import _upstream_tokens
    from neuronix.config.secrets import EnvFileSecretProvider, SecretResolutionError
    from neuronix.config.settings import Settings

    def write(name: str, exposure: dict) -> str:  # type: ignore[type-arg]
        body = profile(exposure=exposure).model_dump(mode="json", by_alias=True, exclude_none=True)
        body["metadata"]["name"] = name
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(body), encoding="utf-8")
        return str(path)

    remote = {
        "mode": "ingress",
        "baseDomain": "m.example",
        "upstreamAuth": {"tokenRef": "env://SPOKE_TOKEN"},
    }
    local = {"mode": "service-dns", "upstreamAuth": {"tokenRef": "env://SPOKE_TOKEN"}}
    no_token = {"mode": "ingress", "baseDomain": "n.example"}
    settings = Settings(
        clusters={
            "profile_files": [write("spoke", remote), write("home", local), write("open", no_token)]
        }
    )
    tokens = await _upstream_tokens(settings, EnvFileSecretProvider({"SPOKE_TOKEN": "t0ken"}))
    assert tokens == {"spoke": "t0ken"}  # not for service-dns, not where no token is configured

    with pytest.raises(SecretResolutionError):  # an unreadable token stops the gateway at start
        await _upstream_tokens(settings, EnvFileSecretProvider({}))
