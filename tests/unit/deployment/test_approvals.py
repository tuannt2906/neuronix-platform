"""Promotion: a production cluster only runs versions approved for it."""

import dataclasses

import httpx
import pytest
from tests.unit.world import PROFILE, World, seed_version

from neuronix.api.app import create_app
from neuronix.clusters.catalog import ClusterCatalog
from neuronix.clusters.profile import ClusterProfile
from neuronix.config.settings import Settings
from neuronix.core.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from neuronix.deployment.service import CreateDeployment, DeploymentService
from neuronix.models.domain import ApprovalStatus, VersionStatus
from neuronix.security.domain import Role

MODEL = "mdl_seed-model"


@pytest.fixture
async def w(world: World) -> World:
    seed_version(world)
    return world


def production(world: World) -> DeploymentService:
    prod = {
        **PROFILE,
        "metadata": {"name": "prod"},
        "spec": {**PROFILE["spec"], "environment": "production"},
    }
    return DeploymentService(
        uow_factory=world.db.uow,
        runtimes=world.runtimes,
        catalog=ClusterCatalog(
            [ClusterProfile.model_validate(PROFILE), ClusterProfile.model_validate(prod)]
        ),
        configured_engines=frozenset({"mock", "vllm"}),
        clock=world.clock,
        approval_environments=frozenset({"production"}),
    )


def cmd(cluster: str) -> CreateDeployment:
    return CreateDeployment(
        slug="chat",
        model_id=MODEL,
        version="1",
        cluster=cluster,
        engine="mock",
        gpu_class="cpu-mock",
        gpus_per_replica=0,
    )


async def test_production_needs_an_approval_and_other_environments_do_not(w: World) -> None:
    service = production(w)
    with pytest.raises(UnprocessableError) as exc:
        await service.create(w.dev, cmd("prod"))
    assert exc.value.code == "approval_required"
    assert "approvals" in exc.value.message

    await service.create(
        w.dev, dataclasses.replace(cmd("test-cluster"), slug="staging-chat")
    )  # not gated

    admin = w.admin
    approval = await w.models.decide_approval(
        admin, MODEL, "1", "production", ApprovalStatus.APPROVED
    )
    assert approval.status is ApprovalStatus.APPROVED
    assert approval.decided_by == admin.id
    dep = await service.create(w.dev, cmd("prod"))
    assert dep.cluster_id == "prod"
    assert "version.approved" in w.db.actions()


async def test_a_rejection_blocks_and_a_later_approval_unblocks(w: World) -> None:
    service = production(w)
    await w.models.decide_approval(w.admin, MODEL, "1", "production", ApprovalStatus.REJECTED)
    with pytest.raises(UnprocessableError):
        await service.create(w.dev, cmd("prod"))
    await w.models.decide_approval(w.admin, MODEL, "1", "production", ApprovalStatus.APPROVED)
    await service.create(w.dev, cmd("prod"))
    [only] = await w.models.list_approvals(w.viewer, MODEL, "1")
    assert only.status is ApprovalStatus.APPROVED  # the decision is replaced, not duplicated


async def test_approvals_are_per_environment(w: World) -> None:
    await w.models.decide_approval(w.admin, MODEL, "1", "staging", ApprovalStatus.APPROVED)
    with pytest.raises(UnprocessableError):
        await production(w).create(w.dev, cmd("prod"))
    envs = [a.environment for a in await w.models.list_approvals(w.viewer, MODEL, "1")]
    assert envs == ["staging"]


async def test_only_project_admins_decide_and_only_for_ready_versions(w: World) -> None:
    for who in (w.dev, w.viewer):
        with pytest.raises(PermissionDeniedError):
            await w.models.decide_approval(who, MODEL, "1", "production", ApprovalStatus.APPROVED)
    with pytest.raises(PermissionDeniedError):
        await w.models.decide_approval(
            w.other_project_admin, MODEL, "1", "production", ApprovalStatus.APPROVED
        )
    with pytest.raises(NotFoundError):
        await w.models.decide_approval(w.admin, MODEL, "9", "production", ApprovalStatus.APPROVED)
    with pytest.raises(InvalidRequestError):
        await w.models.decide_approval(w.admin, MODEL, "1", "Bad Env", ApprovalStatus.APPROVED)
    w.db.versions["ver_seed-model"] = dataclasses.replace(
        w.db.versions["ver_seed-model"], status=VersionStatus.REGISTERING
    )
    with pytest.raises(ConflictError):
        await w.models.decide_approval(w.admin, MODEL, "1", "production", ApprovalStatus.APPROVED)


async def test_approvals_through_the_api(w: World) -> None:
    app = create_app(settings=Settings(), readiness_checks={}, services=w.api_services)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as api:
        key = (await w.auth.create_api_key(w.admin, project_id=w.project_id, name="pa")).full_key
        h = {"Authorization": f"Bearer {key}"}
        url = f"/api/v1/models/{MODEL}/versions/1/approvals"
        r = await api.post(url, headers=h, json={"environment": "production"})
        assert r.status_code == 201
        assert (r.json()["status"], r.json()["environment"]) == ("approved", "production")
        listed = (await api.get(url, headers=h)).json()
        assert [a["environment"] for a in listed] == ["production"]
        bad = await api.post(
            url, headers=h, json={"environment": "production", "decision": "maybe"}
        )
        assert bad.status_code == 400
        dev = await w.auth.create_api_key(
            w.admin, project_id=w.project_id, service_account="d", role=Role.DEVELOPER
        )
        denied = await api.post(
            url, headers={"Authorization": f"Bearer {dev.full_key}"}, json={"environment": "x"}
        )
        assert denied.status_code == 403
