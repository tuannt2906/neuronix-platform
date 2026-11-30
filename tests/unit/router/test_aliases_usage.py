"""Alias use cases and usage summaries."""

from datetime import timedelta

import pytest
from tests.unit.world import World, seed_version

from neuronix.core.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from neuronix.deployment.service import CreateDeployment
from neuronix.router.aliases import AliasTarget


@pytest.fixture
async def w(world: World) -> World:
    seed_version(world)
    return world


async def dep(w: World, slug: str) -> str:
    created = await w.deployments.create(
        w.dev,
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
    return created.id


async def test_alias_lifecycle_and_audit(w: World) -> None:
    d1, d2 = await dep(w, "stable"), await dep(w, "canary")
    alias = await w.aliases.create(
        w.dev,
        name="chat",
        routing_policy="weighted",
        targets=[AliasTarget(d1, weight=9), AliasTarget(d2, weight=1)],
    )
    assert (await w.aliases.get(w.viewer, alias.id)).name == "chat"
    updated = await w.aliases.update(
        w.dev, alias.id, targets=[AliasTarget(d1, weight=1), AliasTarget(d2, weight=1)]
    )
    assert [t.weight for t in updated.targets] == [1, 1]
    await w.aliases.delete(w.dev, alias.id)
    assert await w.aliases.list_aliases(w.dev) == []
    assert [a for a in w.db.actions() if a.startswith("alias.")] == [
        "alias.create",
        "alias.update",
        "alias.delete",
    ]


async def test_alias_validation(w: World) -> None:
    d1 = await dep(w, "one")
    ok = [AliasTarget(d1)]
    with pytest.raises(InvalidRequestError):
        await w.aliases.create(w.dev, name="Bad Name", routing_policy="round_robin", targets=ok)
    with pytest.raises(InvalidRequestError):
        await w.aliases.create(w.dev, name="a", routing_policy="chaos", targets=ok)
    with pytest.raises(InvalidRequestError):
        await w.aliases.create(w.dev, name="a", routing_policy="round_robin", targets=[])
    with pytest.raises(InvalidRequestError):
        await w.aliases.create(w.dev, name="a", routing_policy="round_robin", targets=ok + ok)
    with pytest.raises(InvalidRequestError):
        await w.aliases.create(
            w.dev, name="a", routing_policy="weighted", targets=[AliasTarget(d1, weight=0)]
        )
    with pytest.raises(InvalidRequestError):
        await w.aliases.create(
            w.dev, name="a", routing_policy="round_robin", targets=[AliasTarget("dep_missing")]
        )


async def test_alias_names_are_unique_and_projects_are_isolated(w: World) -> None:
    d1 = await dep(w, "one")
    await w.aliases.create(
        w.dev, name="chat", routing_policy="round_robin", targets=[AliasTarget(d1)]
    )
    with pytest.raises(ConflictError):
        await w.aliases.create(
            w.dev, name="chat", routing_policy="round_robin", targets=[AliasTarget(d1)]
        )
    # another project cannot target this project's deployment, nor read or change the alias
    with pytest.raises(InvalidRequestError):
        await w.aliases.create(
            w.other_project_admin, name="x", routing_policy="round_robin", targets=[AliasTarget(d1)]
        )
    [alias] = await w.aliases.list_aliases(w.dev)
    with pytest.raises(PermissionDeniedError):
        await w.aliases.get(w.other_project_admin, alias.id)
    with pytest.raises(PermissionDeniedError):
        await w.aliases.delete(w.other_project_admin, alias.id)
    with pytest.raises(PermissionDeniedError):
        await w.aliases.create(
            w.viewer, name="v", routing_policy="round_robin", targets=[AliasTarget(d1)]
        )
    with pytest.raises(NotFoundError):
        await w.aliases.get(w.dev, "als_missing")


# ------------------------------------------------------------------------- usage
def row(w: World, model: str, *, status: int = 200, prompt: int = 10, completion: int = 5) -> dict:  # type: ignore[type-arg]
    return {
        "ts": w.clock.now() - timedelta(minutes=5),
        "project_id": w.project_id,
        "api_key_id": "key_1",
        "model_name": model,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "status_code": status,
    }


async def test_usage_summary_groups_and_scopes_to_the_project(w: World) -> None:
    w.db.usage.extend([row(w, "a"), row(w, "a", status=502), row(w, "b")])
    w.db.usage.append({**row(w, "a"), "project_id": "prj_other"})
    by_model = {r["group"]: r for r in await w.usage.summary(w.viewer, group_by="model")}
    assert by_model["a"]["requests"] == 2
    assert by_model["a"]["errors"] == 1
    assert by_model["a"]["prompt_tokens"] == 20
    assert by_model["b"]["requests"] == 1

    metrics = {r["group"]: r for r in await w.usage.metrics_summary(w.viewer)}
    assert metrics["a"]["error_rate"] == 0.5


async def test_usage_validates_inputs(w: World) -> None:
    with pytest.raises(InvalidRequestError):
        await w.usage.summary(w.viewer, group_by="galaxy")
    now = w.clock.now()
    with pytest.raises(InvalidRequestError):
        await w.usage.summary(w.viewer, since=now, until=now)
