"""Fleet metrics exported by the worker."""

from prometheus_client import CollectorRegistry
from tests.unit.world import World, seed_version

from neuronix.deployment.domain import DeploymentState as S
from neuronix.deployment.metrics import DeploymentMetrics
from neuronix.deployment.service import CreateDeployment


def sample(registry: CollectorRegistry, name: str, **labels: str) -> float | None:
    return registry.get_sample_value(name, labels)


async def test_deployments_per_state_and_cluster_reachability_are_exported(world: World) -> None:
    seed_version(world)
    registry = CollectorRegistry()
    metrics = DeploymentMetrics(registry)
    world.reconciler._metrics = metrics  # the worker passes it at construction
    assert sample(registry, "neuronix_deployments", state="READY") == 0  # present before any change

    for slug in ("a", "b"):
        await world.deployments.create(
            world.dev,
            CreateDeployment(
                slug=slug,
                model_id="mdl_seed-model",
                version="1",
                cluster="test-cluster",
                engine="mock",
                gpu_class="cpu-mock",
                gpus_per_replica=0,
            ),
        )
    await world.reconciler.resync_all()
    assert sample(registry, "neuronix_deployments", state=S.PENDING.value) == 2

    await world.reconciler.resync_all()  # both were applied: SCHEDULING now
    await world.reconciler.resync_all()
    assert sample(registry, "neuronix_deployments", state=S.SCHEDULING.value) == 2
    assert sample(registry, "neuronix_deployments", state=S.PENDING.value) == 0

    await world.reconciler.sync_clusters()
    assert sample(registry, "neuronix_cluster_up", cluster="test-cluster") == 1
    world.cluster.unavailable = True
    await world.reconciler.sync_clusters()
    assert sample(registry, "neuronix_cluster_up", cluster="test-cluster") == 0
