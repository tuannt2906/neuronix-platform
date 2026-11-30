"""The deployment controller against a scripted fake cluster (no sleeping, no network)."""

import dataclasses

import pytest
from tests.unit.world import World, seed_version

from neuronix.clusters.domain import ApplyError, Condition, Reason
from neuronix.deployment.domain import Deployment
from neuronix.deployment.domain import DeploymentState as S
from neuronix.deployment.service import CreateDeployment, UpdateDeployment

URL = "http://replica-0"
URL2 = "http://replica-1"


@pytest.fixture
async def w(world: World) -> World:
    seed_version(world)
    return world


async def create(w: World, **kw) -> Deployment:  # type: ignore[no-untyped-def]
    base = {
        "slug": "chat",
        "model_id": "mdl_seed-model",
        "version": "1",
        "cluster": "test-cluster",
        "engine": "mock",
        "gpu_class": "cpu-mock",
        "gpus_per_replica": 0,
    }
    return await w.deployments.create(w.dev, CreateDeployment(**{**base, **kw}))


def state(w: World, dep: Deployment) -> Deployment:
    return w.db.deployments[dep.id]


async def to_ready(w: World, dep: Deployment, urls: list[str] | None = None) -> Deployment:
    urls = urls or [URL]
    await w.reconciler.reconcile(dep.id)
    w.cluster.run(dep.id, scheduled=len(urls), running=len(urls), ready=len(urls), urls=urls)
    for u in urls:
        w.http.serve(u, dep.slug)
    await w.reconciler.reconcile(dep.id)  # SCHEDULING -> LOADING
    await w.reconciler.reconcile(dep.id)  # LOADING -> READY
    return state(w, dep)


async def test_happy_path_pending_to_ready_with_verified_endpoint(w: World) -> None:
    dep = await create(w)

    await w.reconciler.reconcile(dep.id)
    cur = state(w, dep)
    assert cur.state is S.SCHEDULING
    assert cur.observed_generation == 1
    assert w.cluster.apply_calls == 1
    assert w.cluster.workloads[dep.id].spec.generation == 1

    w.cluster.run(dep.id, scheduled=1, running=1)
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.LOADING

    # ready by the readiness probe but the engine does not list the model yet: not serving
    w.cluster.run(dep.id, ready=1, urls=[URL])
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.LOADING
    assert w.db.endpoints.get(dep.id, {}) == {}

    w.http.serve(URL, dep.slug)
    await w.reconciler.reconcile(dep.id)
    cur = state(w, dep)
    assert cur.state is S.READY
    assert cur.serving_generation == 1
    [endpoint] = w.db.endpoints[dep.id].values()
    assert endpoint.url == URL
    assert endpoint.served_model_name == "chat"
    assert endpoint.ready is True
    assert w.publisher.published  # gateways were told
    assert [e.to_state for e in w.db.events] == [S.PENDING, S.SCHEDULING, S.LOADING, S.READY]


async def test_running_is_not_ready_when_only_some_replicas_serve(w: World) -> None:
    dep = await create(w, replicas=2, min_ready=2)
    await w.reconciler.reconcile(dep.id)
    w.cluster.run(dep.id, scheduled=2, running=2, ready=2, urls=[URL, URL2])
    w.http.serve(URL, "chat")  # replica 1 answers 503
    await w.reconciler.reconcile(dep.id)
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.LOADING
    w.http.serve(URL2, "chat")
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.READY
    assert len(w.db.endpoints[dep.id]) == 2


async def test_apply_error_fails_the_deployment_with_the_reason(w: World) -> None:
    w.cluster.apply_error = ApplyError(Reason.INVALID_SPEC, "bad spec")
    dep = await create(w)
    await w.reconciler.reconcile(dep.id)
    cur = state(w, dep)
    assert cur.state is S.FAILED
    assert cur.reason_code == "InvalidSpec"
    assert cur.message == "bad spec"


async def test_crash_loop_fails_the_deployment(w: World) -> None:
    dep = await create(w)
    await w.reconciler.reconcile(dep.id)
    w.cluster.run(dep.id, conditions=(Condition(Reason.CRASH_LOOP, "exited 1"),))
    await w.reconciler.reconcile(dep.id)
    cur = state(w, dep)
    assert (cur.state, cur.reason_code, cur.message) == (S.FAILED, "CrashLoop", "exited 1")


async def test_timeouts_use_the_injected_clock(w: World) -> None:
    dep = await create(w, timeouts={"scheduling_seconds": 30, "loading_seconds": 60})
    await w.reconciler.reconcile(dep.id)
    w.clock.advance(31)
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.FAILED  # nothing ever started

    dep2 = await create(w, slug="slow", timeouts={"loading_seconds": 60})
    await w.reconciler.reconcile(dep2.id)
    w.cluster.run(dep2.id, scheduled=1, running=1)
    await w.reconciler.reconcile(dep2.id)
    assert state(w, dep2).state is S.LOADING
    w.clock.advance(61)
    await w.reconciler.reconcile(dep2.id)
    assert (state(w, dep2).state, state(w, dep2).reason_code) == (S.FAILED, "LoadTimeout")


async def test_unreachable_cluster_leaves_the_state_alone(w: World) -> None:
    dep = await to_ready(w, await create(w))
    assert state(w, dep).state is S.READY
    w.cluster.unavailable = True
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.READY  # says nothing about the workload
    assert w.db.endpoints[dep.id]  # and routing keeps its endpoints
    w.cluster.unavailable = False
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.READY


async def test_losing_a_replica_degrades_then_recovers(w: World) -> None:
    dep = await to_ready(w, await create(w, replicas=2, min_ready=2), [URL, URL2])
    assert dep.state is S.READY

    w.http.down.add(URL2)
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.DEGRADED
    assert [e.url for e in w.db.endpoints[dep.id].values()] == [URL]  # the dead one is not routed

    w.http.down.discard(URL2)
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.READY
    assert len(w.db.endpoints[dep.id]) == 2


async def test_degraded_with_no_replica_for_too_long_fails(w: World) -> None:
    dep = await to_ready(w, await create(w, timeouts={"degraded_grace_seconds": 30}))
    w.http.down.add(URL)
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.DEGRADED
    assert w.db.endpoints[dep.id] == {}
    w.clock.advance(31)
    await w.reconciler.reconcile(dep.id)
    assert (state(w, dep).state, state(w, dep).reason_code) == (S.FAILED, "NoReadyReplicas")


async def test_workload_deleted_behind_our_back_is_reapplied(w: World) -> None:
    dep = await to_ready(w, await create(w))
    w.cluster.workloads.pop(dep.id)
    await w.reconciler.reconcile(dep.id)
    cur = state(w, dep)
    assert (cur.state, cur.reason_code) == (S.PENDING, "WorkloadMissing")
    await w.reconciler.reconcile(dep.id)
    assert dep.id in w.cluster.workloads
    assert state(w, dep).state is S.SCHEDULING


async def test_spec_update_reapplies_and_new_generation_serves(w: World) -> None:
    dep = await to_ready(w, await create(w))
    await w.deployments.update(w.dev, dep.id, UpdateDeployment(replicas=2, min_ready=1))
    assert state(w, dep).generation == 2

    await w.reconciler.reconcile(dep.id)
    assert w.cluster.workloads[dep.id].spec.generation == 2
    assert w.cluster.workloads[dep.id].spec.replicas == 2
    assert state(w, dep).observed_generation == 2

    w.cluster.run(dep.id, running=2, ready=2, urls=[URL, URL2])
    w.http.serve(URL2, "chat")
    await w.reconciler.reconcile(dep.id)
    await w.reconciler.reconcile(dep.id)
    cur = state(w, dep)
    assert (cur.state, cur.serving_generation) == (S.READY, 2)


async def test_failed_deployment_recovers_with_a_new_generation(w: World) -> None:
    w.cluster.apply_error = ApplyError(Reason.INVALID_SPEC, "bad spec")
    dep = await create(w)
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.FAILED
    w.cluster.apply_error = None
    await w.deployments.update(w.dev, dep.id, UpdateDeployment(engine_params={"ttft_ms": 5}))
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.SCHEDULING


async def test_delete_stops_routing_first_drains_then_removes_the_workload(w: World) -> None:
    dep = await to_ready(w, await create(w, timeouts={"drain_seconds": 10}))
    w.publisher.published.clear()
    await w.deployments.delete(w.dev, dep.id)

    await w.reconciler.reconcile(dep.id)
    assert w.db.endpoints[dep.id] == {}  # routing stopped immediately
    assert w.publisher.published  # ... and the gateways were told
    assert dep.id in w.cluster.workloads  # but in-flight requests may still finish
    assert state(w, dep).state is S.TERMINATING

    w.clock.advance(11)
    await w.reconciler.reconcile(dep.id)
    assert dep.id not in w.cluster.workloads
    assert state(w, dep).state is S.TERMINATED
    assert w.db.events[-1].to_state is S.TERMINATED

    deletes = w.cluster.delete_calls
    await w.reconciler.reconcile(dep.id)  # terminated is terminal
    assert w.cluster.delete_calls == deletes


async def test_delete_while_cluster_unreachable_is_retried(w: World) -> None:
    dep = await to_ready(w, await create(w, timeouts={"drain_seconds": 1}))
    await w.deployments.delete(w.dev, dep.id)
    w.clock.advance(5)
    w.cluster.unavailable = True
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.TERMINATING
    w.cluster.unavailable = False
    await w.reconciler.reconcile(dep.id)
    assert state(w, dep).state is S.TERMINATED


async def test_a_deployment_on_an_undeclared_cluster_fails_instead_of_looping(w: World) -> None:
    dep = await create(w)
    w.db.deployments[dep.id] = dataclasses.replace(state(w, dep), cluster_id="gone")
    await w.reconciler.reconcile(dep.id)
    assert (state(w, dep).state, state(w, dep).reason_code) == (S.FAILED, "ClusterNotConfigured")


async def test_reconcile_is_idempotent_and_ignores_unknown_ids(w: World) -> None:
    dep = await create(w)
    await w.reconciler.reconcile("dep_missing")
    await w.reconciler.reconcile(dep.id)
    await w.reconciler.reconcile(dep.id)
    await w.reconciler.reconcile(dep.id)
    assert w.cluster.apply_calls == 1  # SCHEDULING is not re-applied for the same generation
    assert [e.to_state for e in w.db.events] == [S.PENDING, S.SCHEDULING]


async def test_resync_all_visits_every_unfinished_deployment_and_survives_failures(
    w: World,
) -> None:
    a, b = await create(w), await create(w, slug="other")
    await w.reconciler.resync_all()
    assert state(w, a).state is S.SCHEDULING
    assert state(w, b).state is S.SCHEDULING

    original = w.factory.for_cluster

    def boom(profile):  # type: ignore[no-untyped-def]
        raise RuntimeError("unexpected")

    w.factory.for_cluster = boom  # type: ignore[method-assign]
    try:
        await w.reconciler.resync_all()  # must not raise
    finally:
        w.factory.for_cluster = original  # type: ignore[method-assign]


async def test_cluster_sync_publishes_profiles_status_and_inventory(w: World) -> None:
    await w.reconciler.sync_clusters()
    record = w.db.clusters["test-cluster"]
    assert record.status == "ready"
    assert record.adapter_kind == "fake"
    inventory = record.gpu_inventory
    assert inventory is not None
    assert {c["name"] for c in inventory["classes"]} == {"cpu-mock", "a100"}

    w.cluster.unavailable = True
    await w.reconciler.sync_clusters()
    assert w.db.clusters["test-cluster"].status == "unreachable"
    assert w.db.clusters["test-cluster"].gpu_inventory is None


async def test_gpu_allocation_shows_up_in_the_inventory(w: World) -> None:
    dep = await create(w, engine="vllm", gpu_class="a100", gpus_per_replica=2, replicas=2)
    await w.reconciler.reconcile(dep.id)
    await w.reconciler.sync_clusters()
    classes = {c["name"]: c for c in w.db.clusters["test-cluster"].gpu_inventory["classes"]}  # type: ignore[index]
    assert classes["a100"]["allocated"] == 4


async def test_cluster_views_for_the_api(w: World) -> None:
    await w.reconciler.sync_clusters()
    [view] = await w.clusters.list_clusters(w.viewer)
    assert (view.id, view.status, view.adapter) == ("test-cluster", "ready", "fake")
    resources = await w.clusters.gpu_resources(w.viewer, None)
    assert resources[0]["cluster"] == "test-cluster"
    from neuronix.core.errors import NotFoundError

    with pytest.raises(NotFoundError):
        await w.clusters.get(w.viewer, "nope")


async def test_a_cluster_with_unusable_credentials_does_not_block_the_others(w: World) -> None:
    from tests.unit.world import PROFILE

    from neuronix.clusters.catalog import ClusterCatalog
    from neuronix.clusters.factory import DefaultClusterFactory
    from neuronix.clusters.profile import ClusterProfile
    from neuronix.config.secrets import EnvFileSecretProvider
    from neuronix.deployment.reconciler import DeploymentReconciler

    bad = ClusterProfile.model_validate(
        {
            "apiVersion": "neuronix.io/v1alpha1",
            "kind": "ClusterProfile",
            "metadata": {"name": "a-broken"},  # sorts before the healthy one
            "spec": {
                "adapter": "kubernetes",
                "environment": "test",
                "access": {"mode": "kubeconfig", "credentialsRef": "env://NO_SUCH_KUBECONFIG"},
                "namespaces": {"workloads": "models"},
                "modelStorage": {"artifactEndpoint": "https://s3"},
            },
        }
    )
    good = ClusterProfile.model_validate(PROFILE)
    reconciler = DeploymentReconciler(
        uow_factory=w.db.uow,
        runtimes=w.runtimes,
        catalog=ClusterCatalog([bad, good]),
        factory=DefaultClusterFactory(secrets=EnvFileSecretProvider({})),
        images={},
        http=w.http,
        publisher=w.publisher,
        clock=w.clock,
    )
    await reconciler.sync_clusters()
    assert w.db.clusters["a-broken"].status == "unreachable"
    assert "NO_SUCH_KUBECONFIG" in (w.db.clusters["a-broken"].status_detail or "")
    assert (
        w.db.clusters["test-cluster"].status == "ready"
    )  # the healthy cluster still got its status
