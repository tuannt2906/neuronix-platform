"""Deployment use cases: validation, idempotency, update, delete, RBAC, audit."""

import dataclasses

import pytest
from tests.unit.world import World, seed_version

from neuronix.core.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from neuronix.deployment.domain import DeploymentState
from neuronix.deployment.service import CreateDeployment, DeploymentService, UpdateDeployment
from neuronix.models.domain import VersionStatus


def cmd(world: World, **kw) -> CreateDeployment:  # type: ignore[no-untyped-def]
    base = {
        "slug": "chat-prod",
        "model_id": "mdl_seed-model",
        "version": "1",
        "cluster": "test-cluster",
        "engine": "mock",
        "gpu_class": "cpu-mock",
        "gpus_per_replica": 0,
    }
    return CreateDeployment(**{**base, **kw})


@pytest.fixture
async def w(world: World) -> World:
    seed_version(world)
    return world


async def test_create_records_pending_deployment_event_and_audit(w: World) -> None:
    dep = await w.deployments.create(w.dev, cmd(w))
    assert dep.state is DeploymentState.PENDING
    assert dep.generation == 1
    assert dep.observed_generation == 0
    assert dep.project_id == w.project_id
    assert dep.model_version_id == "ver_seed-model"
    assert [e.to_state for e in w.db.events] == [DeploymentState.PENDING]
    assert "deployment.create" in w.db.actions()


async def test_viewer_cannot_create_but_can_read(w: World) -> None:
    with pytest.raises(PermissionDeniedError):
        await w.deployments.create(w.viewer, cmd(w))
    dep = await w.deployments.create(w.dev, cmd(w))
    detail = await w.deployments.get(w.viewer, dep.id)
    assert detail.deployment.id == dep.id


async def test_other_projects_cannot_see_or_touch_a_deployment(w: World) -> None:
    dep = await w.deployments.create(w.dev, cmd(w))
    with pytest.raises(PermissionDeniedError):
        await w.deployments.get(w.other_project_admin, dep.id)
    with pytest.raises(PermissionDeniedError):
        await w.deployments.delete(w.other_project_admin, dep.id)
    page, _ = await w.deployments.list(w.other_project_admin)
    assert page == []


async def test_slug_must_be_unique_among_live_deployments(w: World) -> None:
    first = await w.deployments.create(w.dev, cmd(w))
    with pytest.raises(ConflictError):
        await w.deployments.create(w.dev, cmd(w))
    await w.deployments.delete(w.dev, first.id)
    # TERMINATING still holds the name; only TERMINATED frees it
    with pytest.raises(ConflictError):
        await w.deployments.create(w.dev, cmd(w))
    w.db.deployments[first.id] = dataclasses.replace(
        w.db.deployments[first.id], state=DeploymentState.TERMINATED
    )
    again = await w.deployments.create(w.dev, cmd(w))
    assert again.id != first.id


@pytest.mark.parametrize("slug", ["", "Upper", "-lead", "a" * 64, "has space", "under_score"])
async def test_invalid_slugs_are_rejected(w: World, slug: str) -> None:
    with pytest.raises(InvalidRequestError):
        await w.deployments.create(w.dev, cmd(w, slug=slug))


@pytest.mark.parametrize(
    "kw",
    [
        {"replicas": 0},
        {"replicas": 2, "min_ready": 3},
        {"min_ready": 0},
        {"gpus_per_replica": -1},
        {"timeouts": {"loading_seconds": 0}},
        {"timeouts": {"nonsense": 5}},
    ],
)
async def test_invalid_sizes_and_timeouts_are_rejected(w: World, kw: dict) -> None:  # type: ignore[type-arg]
    with pytest.raises(InvalidRequestError):
        await w.deployments.create(w.dev, cmd(w, **kw))


async def test_unknown_engine_and_unknown_cluster(w: World) -> None:
    with pytest.raises(InvalidRequestError):
        await w.deployments.create(w.dev, cmd(w, engine="nope"))
    with pytest.raises(NotFoundError):
        await w.deployments.create(w.dev, cmd(w, cluster="elsewhere"))


async def test_engine_without_configured_image_is_a_clear_422(w: World) -> None:
    svc = DeploymentService(
        uow_factory=w.db.uow,
        runtimes=w.runtimes,
        catalog=w.catalog,
        configured_engines=frozenset(),
        clock=w.clock,
    )
    with pytest.raises(UnprocessableError) as exc:
        await svc.create(w.dev, cmd(w))
    assert exc.value.code == "engine_not_configured"


async def test_version_must_exist_and_be_ready(w: World) -> None:
    with pytest.raises(NotFoundError):
        await w.deployments.create(w.dev, cmd(w, version="9"))
    with pytest.raises(NotFoundError):
        await w.deployments.create(w.dev, cmd(w, model_id="mdl_missing"))
    w.db.versions["ver_seed-model"] = dataclasses.replace(
        w.db.versions["ver_seed-model"], status=VersionStatus.REGISTERING
    )
    with pytest.raises(ConflictError):
        await w.deployments.create(w.dev, cmd(w))


async def test_gpu_class_and_fit_checks(w: World) -> None:
    with pytest.raises(UnprocessableError) as exc:
        await w.deployments.create(w.dev, cmd(w, gpu_class="h200"))
    assert exc.value.code == "no_fit"
    seed_version(w, name="huge", gib=400)
    with pytest.raises(UnprocessableError) as exc2:
        await w.deployments.create(
            w.dev, cmd(w, model_id="mdl_huge", slug="huge", gpu_class="a100", gpus_per_replica=2)
        )
    assert exc2.value.code == "no_fit"


async def test_cluster_limits(w: World) -> None:
    with pytest.raises(UnprocessableError):
        await w.deployments.create(w.dev, cmd(w, replicas=4, min_ready=1))
    for i in range(4):
        await w.deployments.create(w.dev, cmd(w, slug=f"d{i}"))
    with pytest.raises(UnprocessableError) as exc:
        await w.deployments.create(w.dev, cmd(w, slug="one-too-many"))
    assert exc.value.code == "no_fit"


async def test_engine_params_are_validated_and_extra_args_are_admin_only(w: World) -> None:
    with pytest.raises(UnprocessableError) as exc:
        await w.deployments.create(w.dev, cmd(w, engine_params={"ttft_ms": -5}))
    assert exc.value.code == "engine_params_invalid"
    with pytest.raises(UnprocessableError):
        await w.deployments.create(w.dev, cmd(w, engine_params={"unknown_knob": 1}))

    vllm = cmd(
        w,
        engine="vllm",
        gpu_class="a100",
        gpus_per_replica=1,
        engine_params={"extra_args": ["--enforce-eager"]},
    )
    with pytest.raises(PermissionDeniedError):
        await w.deployments.create(w.dev, vllm)
    admin_dep = await w.deployments.create(w.admin, vllm)
    assert admin_dep.engine_params["extra_args"] == ["--enforce-eager"]


async def test_engine_rules_tensor_parallel_and_supported_engines(w: World) -> None:
    w.db.versions["ver_seed-model"] = dataclasses.replace(
        w.db.versions["ver_seed-model"], supported_engines=("vllm",)
    )
    with pytest.raises(UnprocessableError):
        await w.deployments.create(w.dev, cmd(w))  # mock not among supported engines
    w.db.versions["ver_seed-model"] = dataclasses.replace(
        w.db.versions["ver_seed-model"], supported_engines=()
    )
    with pytest.raises(UnprocessableError):  # mock cannot use more than one GPU per replica
        await w.deployments.create(w.dev, cmd(w, gpus_per_replica=2, gpu_class="a100"))


async def test_idempotency_key_replays_and_detects_mismatch(w: World) -> None:
    first = await w.deployments.create(w.dev, cmd(w), idempotency_key="k1")
    replay = await w.deployments.create(w.dev, cmd(w), idempotency_key="k1")
    assert replay.id == first.id
    assert len(w.db.deployments) == 1
    with pytest.raises(ConflictError) as exc:
        await w.deployments.create(w.dev, cmd(w, slug="other"), idempotency_key="k1")
    assert exc.value.code == "idempotency_mismatch"


async def test_update_bumps_generation_and_returns_to_pending(w: World) -> None:
    dep = await w.deployments.create(w.dev, cmd(w, replicas=1))
    updated = await w.deployments.update(w.dev, dep.id, UpdateDeployment(replicas=2))
    assert (updated.generation, updated.replicas, updated.state) == (
        2,
        2,
        DeploymentState.PENDING,
    )
    assert "deployment.update" in w.db.actions()
    noop = await w.deployments.update(w.dev, dep.id, UpdateDeployment(replicas=2))
    assert noop.generation == 2  # no change, no new generation


async def test_update_validates(w: World) -> None:
    dep = await w.deployments.create(w.dev, cmd(w))
    with pytest.raises(InvalidRequestError):
        await w.deployments.update(w.dev, dep.id, UpdateDeployment(min_ready=5))
    with pytest.raises(UnprocessableError):
        await w.deployments.update(w.dev, dep.id, UpdateDeployment(replicas=9, min_ready=1))
    with pytest.raises(UnprocessableError):
        await w.deployments.update(w.dev, dep.id, UpdateDeployment(engine_params={"ttft_ms": -1}))
    with pytest.raises(NotFoundError):
        await w.deployments.update(w.dev, "dep_missing", UpdateDeployment(replicas=2))


async def test_delete_is_idempotent_and_blocks_updates(w: World) -> None:
    dep = await w.deployments.create(w.dev, cmd(w))
    gone = await w.deployments.delete(w.dev, dep.id)
    assert gone.state is DeploymentState.TERMINATING
    again = await w.deployments.delete(w.dev, dep.id)
    assert again.state is DeploymentState.TERMINATING
    assert w.db.actions().count("deployment.delete") == 1
    with pytest.raises(ConflictError):
        await w.deployments.update(w.dev, dep.id, UpdateDeployment(replicas=2))


async def test_listing_filters_and_paginates(w: World) -> None:
    for i in range(3):
        await w.deployments.create(w.dev, cmd(w, slug=f"d{i}"))
    page1, cursor = await w.deployments.list(w.dev, limit=2)
    assert len(page1) == 2
    assert cursor
    page2, cursor2 = await w.deployments.list(w.dev, limit=2, cursor=cursor)
    assert len(page2) == 1
    assert cursor2 is None
    none, _ = await w.deployments.list(w.dev, state="READY")
    assert none == []


async def test_models_in_use_cannot_be_archived(w: World) -> None:
    await w.deployments.create(w.dev, cmd(w))
    with pytest.raises(ConflictError):
        await w.models.archive_model(w.admin, "mdl_seed-model")
