"""SQL behaviour of the serving tables on real PostgreSQL: constraints, snapshot, usage."""

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from neuronix.core.usage import UsageEvent
from neuronix.database.engine import create_session_factory
from neuronix.database.repositories.routing import snapshot_loader
from neuronix.database.uow import SqlUnitOfWork
from neuronix.deployment.domain import (
    ClusterRecord,
    Deployment,
    DeploymentEvent,
    DeploymentState,
    EndpointRecord,
    Timeouts,
)
from neuronix.models.domain import Model, ModelVersion, Task, VersionSource, VersionStatus
from neuronix.router.aliases import Alias, AliasTarget
from neuronix.security.domain import ProjectRecord

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(engine)


async def seed(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with SqlUnitOfWork(sessions) as uow:
        await uow.projects.add(ProjectRecord("prj_1", "acme", "Acme"))
        await uow.models.add(Model("mdl_1", "prj_1", "llama", Task.CHAT, NOW))
        await uow.versions.add(
            ModelVersion(
                "ver_1",
                "mdl_1",
                "1",
                VersionStatus.READY,
                VersionSource.UPLOAD,
                NOW,
                artifact_uri="s3://b/x/",
            )
        )
        await uow.clusters.upsert(ClusterRecord("c1", "fake", "test", {"k": "v"}, "hash-1"), NOW)
        await uow.commit()


def deployment(dep_id: str = "dep_1", slug: str = "chat", **kw) -> Deployment:  # type: ignore[no-untyped-def]
    base = {
        "id": dep_id,
        "project_id": "prj_1",
        "slug": slug,
        "model_version_id": "ver_1",
        "cluster_id": "c1",
        "engine": "mock",
        "gpu_class": "cpu-mock",
        "gpus_per_replica": 0,
        "replicas": 1,
        "min_ready": 1,
        "engine_params": {"ttft_ms": 5},
        "timeouts": Timeouts(),
        "state": DeploymentState.PENDING,
        "state_since": NOW,
        "created_at": NOW,
    }
    return Deployment(**{**base, **kw})


async def test_deployment_round_trip_and_optimistic_fields(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)
    async with SqlUnitOfWork(sessions) as uow:
        await uow.deployments.add(deployment(idempotency_key="k1"))
        await uow.deployments.add_event(
            DeploymentEvent("dep_1", DeploymentState.PENDING, 1, NOW, None, "Created")
        )
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        got = await uow.deployments.get("dep_1")
        assert got == deployment(idempotency_key="k1")
        assert await uow.deployments.get_by_idempotency_key("prj_1", "k1") == got
        assert await uow.deployments.get_by_idempotency_key("prj_1", "other") is None
        assert (await uow.deployments.get_live_by_slug("prj_1", "chat")) == got
        updated = dataclasses.replace(got, state=DeploymentState.READY, generation=2)
        await uow.deployments.update(updated)
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        got2 = await uow.deployments.get("dep_1")
        assert got2 is not None
        assert (got2.state, got2.generation) == (DeploymentState.READY, 2)
        [event] = await uow.deployments.list_events("dep_1", 10)
        assert (event.to_state, event.reason_code) == (DeploymentState.PENDING, "Created")
        assert await uow.deployments.count_live_on_cluster("c1") == 1
        assert [d.id for d in await uow.deployments.list_unfinished()] == ["dep_1"]


async def test_live_slugs_are_unique_per_project_but_terminated_ones_free_the_name(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)
    async with SqlUnitOfWork(sessions) as uow:
        await uow.deployments.add(deployment("dep_1"))
        await uow.commit()
    with pytest.raises(IntegrityError):  # noqa: PT012 - the whole transaction must fail
        async with SqlUnitOfWork(sessions) as uow:
            await uow.deployments.add(deployment("dep_2"))
            await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        first = await uow.deployments.get("dep_1")
        assert first is not None
        await uow.deployments.update(dataclasses.replace(first, state=DeploymentState.TERMINATED))
        await uow.deployments.add(deployment("dep_2"))
        await uow.commit()
        assert (await uow.deployments.get_live_by_slug("prj_1", "chat")).id == "dep_2"  # type: ignore[union-attr]
        assert await uow.deployments.count_live_on_cluster("c1") == 1


async def test_idempotency_keys_are_unique_per_project(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)
    async with SqlUnitOfWork(sessions) as uow:
        await uow.deployments.add(deployment("dep_1", "a", idempotency_key="k"))
        await uow.commit()
    with pytest.raises(IntegrityError):  # noqa: PT012 - the whole transaction must fail
        async with SqlUnitOfWork(sessions) as uow:
            await uow.deployments.add(deployment("dep_2", "b", idempotency_key="k"))
            await uow.commit()


async def test_endpoints_replace_reports_real_changes_only(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)
    async with SqlUnitOfWork(sessions) as uow:
        await uow.deployments.add(deployment())
        await uow.commit()

    def ep(replica: str, url: str) -> EndpointRecord:
        return EndpointRecord(f"ep_{replica}", "dep_1", replica, url, "docker", "chat", True, NOW)

    async with SqlUnitOfWork(sessions) as uow:
        assert await uow.deployments.replace_endpoints("dep_1", [ep("r0", "http://a")], NOW)
        assert not await uow.deployments.replace_endpoints("dep_1", [ep("r0", "http://a")], NOW)
        assert await uow.deployments.replace_endpoints(
            "dep_1", [ep("r0", "http://a"), ep("r1", "http://b")], NOW
        )
        assert await uow.deployments.replace_endpoints("dep_1", [ep("r1", "http://b2")], NOW)
        assert [e.url for e in await uow.deployments.list_endpoints("dep_1")] == ["http://b2"]
        assert await uow.deployments.replace_endpoints("dep_1", [], NOW)
        await uow.commit()


async def test_search_filters_and_pages(sessions: async_sessionmaker[AsyncSession]) -> None:
    await seed(sessions)
    async with SqlUnitOfWork(sessions) as uow:
        for i in range(3):
            await uow.deployments.add(deployment(f"dep_{i}", f"s{i}"))
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        first = await uow.deployments.search(
            project_id="prj_1",
            state=None,
            cluster_id=None,
            model_version_id=None,
            limit=2,
            after_id=None,
        )
        assert [d.id for d in first] == ["dep_0", "dep_1"]
        rest = await uow.deployments.search(
            project_id="prj_1",
            state="PENDING",
            cluster_id="c1",
            model_version_id="ver_1",
            limit=5,
            after_id="dep_1",
        )
        assert [d.id for d in rest] == ["dep_2"]
        assert not await uow.deployments.search(
            project_id="prj_other",
            state=None,
            cluster_id=None,
            model_version_id=None,
            limit=5,
            after_id=None,
        )


async def test_versions_with_live_deployments_are_in_use_and_cannot_be_deleted(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)
    async with SqlUnitOfWork(sessions) as uow:
        assert await uow.versions.in_use(["ver_1"]) == []
        await uow.deployments.add(deployment())
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        assert await uow.versions.in_use(["ver_1"]) == ["ver_1"]
    with pytest.raises(IntegrityError):  # noqa: PT012 - RESTRICT: the database backs up the service rule
        async with SqlUnitOfWork(sessions) as uow:
            await uow._session.execute(  # type: ignore[union-attr]
                text("DELETE FROM model_versions WHERE id = 'ver_1'")
            )
            await uow.commit()


async def test_clusters_upsert_keeps_status_and_records_inventory(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with SqlUnitOfWork(sessions) as uow:
        await uow.clusters.upsert(ClusterRecord("c9", "docker", "dev", {"a": 1}, "h1"), NOW)
        await uow.clusters.set_status("c9", "ready", "ok", {"classes": []}, NOW)
        await uow.clusters.upsert(ClusterRecord("c9", "docker", "dev", {"a": 2}, "h2"), NOW)
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        c = await uow.clusters.get("c9")
        assert c is not None
        assert (c.status, c.profile_hash, c.gpu_inventory) == ("ready", "h2", {"classes": []})
        assert c.last_seen_at is not None
        assert [x.id for x in await uow.clusters.list_all()] == ["c9"]


async def test_aliases_and_the_routing_snapshot(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)
    async with SqlUnitOfWork(sessions) as uow:
        await uow.deployments.add(deployment("dep_a", "stable"))
        await uow.deployments.add(deployment("dep_b", "canary"))
        await uow.deployments.add(deployment("dep_c", "gone", state=DeploymentState.TERMINATED))
        ready = EndpointRecord("ep_a", "dep_a", "r0", "http://a/", "docker", "stable", True, NOW)
        await uow.deployments.replace_endpoints("dep_a", [ready], NOW)
        await uow.aliases.add(
            Alias(
                "als_1",
                "prj_1",
                "chat",
                "weighted",
                (
                    AliasTarget("dep_a", 9, 0),
                    AliasTarget("dep_b", 1, 1),
                    AliasTarget("dep_c", 5, 2),
                ),
            )
        )
        await uow.commit()

    snap = await snapshot_loader(sessions)()
    stable = snap.route("prj_1", "stable")
    assert stable is not None
    assert [e.url for e in stable.targets[0].endpoints] == ["http://a"]  # normalised
    assert snap.route("prj_1", "gone") is None  # terminated deployments are not routable
    canary = snap.route("prj_1", "canary")
    assert canary is not None
    assert canary.targets[0].endpoints == ()  # exists but has nothing ready
    alias = snap.route("prj_1", "chat")
    assert alias is not None
    assert (alias.kind, alias.policy) == ("alias", "weighted")
    assert [(t.deployment_id, t.weight) for t in alias.targets] == [("dep_a", 9), ("dep_b", 1)]
    assert snap.visible_names("prj_1") == ["chat", "stable"]

    async with SqlUnitOfWork(sessions) as uow:
        alias_row = await uow.aliases.get("als_1")
        assert alias_row is not None
        await uow.aliases.replace(dataclasses.replace(alias_row, targets=(AliasTarget("dep_b"),)))
        assert await uow.aliases.deployment_project("dep_a") == "prj_1"
        assert await uow.aliases.deployment_project("nope") is None
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        got = await uow.aliases.get_by_name("prj_1", "chat")
        assert got is not None
        assert [t.deployment_id for t in got.targets] == ["dep_b"]
        await uow.aliases.delete("als_1")
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        assert await uow.aliases.list_for_project("prj_1") == []


async def test_usage_is_stored_and_summarised(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)

    def event(model: str, status: int = 200, **kw) -> dict:  # type: ignore[no-untyped-def,type-arg]
        return UsageEvent(
            ts=NOW + timedelta(minutes=1),
            model_name=model,
            endpoint="chat",
            status_code=status,
            duration_ms=10,
            project_id="prj_1",
            prompt_tokens=10,
            completion_tokens=5,
            **kw,
        ).to_row()

    async with SqlUnitOfWork(sessions) as uow:
        await uow.usage.add_many([event("a"), event("a", 502), event("b", request_id="r1")])
        await uow.usage.add_many([])
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        rows = {
            r["group"]: r
            for r in await uow.usage.summary("prj_1", NOW, NOW + timedelta(hours=1), "model")
        }
        assert (rows["a"]["requests"], rows["a"]["errors"], rows["a"]["prompt_tokens"]) == (
            2,
            1,
            20,
        )
        assert rows["b"]["requests"] == 1
        assert not await uow.usage.summary("prj_other", NOW, NOW + timedelta(hours=1), "model")
        assert not await uow.usage.summary(
            None, NOW + timedelta(hours=2), NOW + timedelta(hours=3), "key"
        )
        [day] = await uow.usage.summary(None, NOW, NOW + timedelta(hours=1), "day")
        assert day["requests"] == 3


async def test_the_snapshot_attaches_upstream_tokens_to_remote_endpoints_only(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(sessions)

    def endpoint(dep: str, exposure: str, url: str) -> EndpointRecord:
        return EndpointRecord(f"ep_{dep}", dep, "r0", url, exposure, dep, True, NOW)

    async with SqlUnitOfWork(sessions) as uow:
        await uow.clusters.upsert(ClusterRecord("c2", "kubernetes", "prod", {}, "h2"), NOW)
        await uow.deployments.add(deployment("dep_remote", "remote", cluster_id="c2"))
        await uow.deployments.add(deployment("dep_home", "home", cluster_id="c1"))
        await uow.deployments.add(deployment("dep_open", "open", cluster_id="c1"))
        await uow.deployments.replace_endpoints(
            "dep_remote", [endpoint("dep_remote", "ingress", "https://spoke.example/")], NOW
        )
        await uow.deployments.replace_endpoints(
            "dep_home", [endpoint("dep_home", "docker", "http://nx-home-0:8000")], NOW
        )
        await uow.deployments.replace_endpoints(
            "dep_open", [endpoint("dep_open", "ingress", "https://open.example")], NOW
        )
        await uow.commit()

    snap = await snapshot_loader(sessions, {"c2": "spoke-token"})()

    def only(name: str):  # type: ignore[no-untyped-def]
        route = snap.route("prj_1", name)
        assert route is not None
        return route.targets[0].endpoints[0]

    assert only("remote").bearer == "spoke-token"
    assert only("home").bearer is None  # in-cluster/container endpoints never get one
    assert only("open").bearer is None  # a remote cluster without a configured token


async def test_version_approvals_are_stored_per_environment_and_replaced_on_a_new_decision(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    from neuronix.models.domain import Approval, ApprovalStatus

    await seed(sessions)
    async with SqlUnitOfWork(sessions) as uow:
        assert await uow.versions.get_approval("ver_1", "production") is None
        await uow.versions.set_approval(
            Approval("ver_1", "production", ApprovalStatus.REJECTED, None, NOW)
        )
        await uow.versions.set_approval(
            Approval("ver_1", "staging", ApprovalStatus.APPROVED, None, NOW)
        )
        await uow.commit()
    later = NOW + timedelta(hours=1)
    async with SqlUnitOfWork(sessions) as uow:
        await uow.versions.set_approval(
            Approval("ver_1", "production", ApprovalStatus.APPROVED, None, later)
        )
        await uow.commit()
    async with SqlUnitOfWork(sessions) as uow:
        got = await uow.versions.get_approval("ver_1", "production")
        assert got is not None
        assert (got.status, got.decided_at) == (ApprovalStatus.APPROVED, later)
        listed = await uow.versions.list_approvals("ver_1")
        assert [(a.environment, a.status) for a in listed] == [
            ("production", ApprovalStatus.APPROVED),
            ("staging", ApprovalStatus.APPROVED),
        ]
