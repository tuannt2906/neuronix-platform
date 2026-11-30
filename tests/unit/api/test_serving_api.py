"""The serving half of the management API over ASGI (deployments, clusters, aliases, usage)."""

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from tests.unit.world import World, seed_version

from neuronix.api.app import create_app
from neuronix.config.settings import Settings

BODY = {
    "slug": "chat",
    "model_id": "mdl_seed-model",
    "version": "1",
    "cluster": "test-cluster",
    "engine": "mock",
    "gpu_class": "cpu-mock",
    "gpus_per_replica": 0,
}


@pytest.fixture
async def api(world: World) -> AsyncIterator[httpx.AsyncClient]:
    seed_version(world)
    app = create_app(settings=Settings(), readiness_checks={}, services=world.api_services)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        yield client


async def headers(world: World, role: str = "developer") -> dict[str, str]:
    from neuronix.security.domain import Role

    created = await world.auth.create_api_key(
        world.admin, project_id=world.project_id, service_account=f"{role}-api", role=Role(role)
    )
    return {"Authorization": f"Bearer {created.full_key}"}


async def test_serving_routes_require_authentication(api: httpx.AsyncClient) -> None:
    for method, path in [
        ("POST", "/api/v1/deployments"),
        ("GET", "/api/v1/deployments"),
        ("GET", "/api/v1/clusters"),
        ("GET", "/api/v1/engines"),
        ("GET", "/api/v1/aliases"),
        ("GET", "/api/v1/usage"),
        ("GET", "/api/v1/gpu/resources"),
    ]:
        assert (await api.request(method, path)).status_code == 401, path


async def test_deployment_lifecycle_through_the_api(api: httpx.AsyncClient, world: World) -> None:
    h = await headers(world)
    created = await api.post("/api/v1/deployments", headers=h, json=BODY)
    assert created.status_code == 202
    dep = created.json()
    assert dep["state"] == "PENDING"
    assert dep["inference"] == {"model": "chat", "base_path": "/v1"}

    await world.reconciler.reconcile(dep["id"])
    world.cluster.run(dep["id"], running=1, ready=1, urls=["http://r0"])
    world.http.serve("http://r0", "chat")
    await world.reconciler.reconcile(dep["id"])
    await world.reconciler.reconcile(dep["id"])

    got = (await api.get(f"/api/v1/deployments/{dep['id']}", headers=h)).json()
    assert got["state"] == "READY"
    assert got["ready_replicas"] == 1
    assert got["events"][0]["to_state"] == "READY"  # newest first

    events = (await api.get(f"/api/v1/deployments/{dep['id']}/events", headers=h)).json()
    assert {e["to_state"] for e in events} == {"PENDING", "SCHEDULING", "LOADING", "READY"}

    patched = await api.patch(
        f"/api/v1/deployments/{dep['id']}", headers=h, json={"replicas": 2, "min_ready": 1}
    )
    assert (patched.status_code, patched.json()["generation"]) == (202, 2)

    listed = (await api.get("/api/v1/deployments", headers=h, params={"limit": 1})).json()
    assert [d["id"] for d in listed["items"]] == [dep["id"]]

    deleted = await api.delete(f"/api/v1/deployments/{dep['id']}", headers=h)
    assert (deleted.status_code, deleted.json()["state"]) == (202, "TERMINATING")


async def test_idempotency_key_header_makes_create_safe_to_retry(
    api: httpx.AsyncClient, world: World
) -> None:
    h = {**await headers(world), "Idempotency-Key": "abc"}
    a = await api.post("/api/v1/deployments", headers=h, json=BODY)
    b = await api.post("/api/v1/deployments", headers=h, json=BODY)
    assert a.json()["id"] == b.json()["id"]
    c = await api.post("/api/v1/deployments", headers=h, json={**BODY, "slug": "other"})
    assert (c.status_code, c.json()["code"]) == (409, "idempotency_mismatch")


@pytest.mark.parametrize(
    ("patch", "status", "code"),
    [
        ({"gpu_class": "h200"}, 422, "no_fit"),
        ({"engine": "nope"}, 400, "invalid_request"),
        ({"engine_params": {"ttft_ms": -1}}, 422, "engine_params_invalid"),
        ({"cluster": "elsewhere"}, 404, "not_found"),
        ({"slug": "Bad Slug"}, 400, "invalid_request"),
        ({"replicas": 0}, 400, "invalid_request"),
        ({"model_id": "mdl_none"}, 404, "not_found"),
    ],
)
async def test_create_errors_are_typed_problem_documents(
    api: httpx.AsyncClient, world: World, patch: dict[str, Any], status: int, code: str
) -> None:
    r = await api.post("/api/v1/deployments", headers=await headers(world), json={**BODY, **patch})
    assert r.status_code == status
    assert r.headers["content-type"] == "application/problem+json"
    assert r.json()["code"] == code


async def test_viewers_read_but_cannot_write(api: httpx.AsyncClient, world: World) -> None:
    dep = (await api.post("/api/v1/deployments", headers=await headers(world), json=BODY)).json()
    viewer = await headers(world, "viewer")
    assert (await api.get(f"/api/v1/deployments/{dep['id']}", headers=viewer)).status_code == 200
    assert (await api.post("/api/v1/deployments", headers=viewer, json=BODY)).status_code == 403
    assert (await api.delete(f"/api/v1/deployments/{dep['id']}", headers=viewer)).status_code == 403
    assert (await api.get("/api/v1/clusters", headers=viewer)).status_code == 200


async def test_clusters_engines_and_gpu_resources(api: httpx.AsyncClient, world: World) -> None:
    h = await headers(world, "viewer")
    await world.reconciler.sync_clusters()
    [cluster] = (await api.get("/api/v1/clusters", headers=h)).json()
    assert (cluster["id"], cluster["status"]) == ("test-cluster", "ready")
    assert {c["name"] for c in cluster["gpu_classes"]} == {"cpu-mock", "a100"}
    assert (await api.get("/api/v1/clusters/test-cluster", headers=h)).status_code == 200
    assert (await api.get("/api/v1/clusters/nope", headers=h)).status_code == 404

    engines = {e["engine"]: e for e in (await api.get("/api/v1/engines", headers=h)).json()}
    assert engines["mock"]["configured"] is True
    assert "ttft_ms" in engines["mock"]["params_schema"]["properties"]
    assert engines["vllm"]["tensor_parallel"] is True

    gpu = (await api.get("/api/v1/gpu/resources", headers=h)).json()
    assert gpu[0]["cluster"] == "test-cluster"


async def test_aliases_through_the_api(api: httpx.AsyncClient, world: World) -> None:
    h = await headers(world)
    d1 = (await api.post("/api/v1/deployments", headers=h, json=BODY)).json()["id"]
    d2 = (await api.post("/api/v1/deployments", headers=h, json={**BODY, "slug": "canary"})).json()[
        "id"
    ]
    body = {
        "name": "support",
        "routing_policy": "weighted",
        "targets": [
            {"deployment_id": d1, "weight": 9},
            {"deployment_id": d2, "weight": 1},
        ],
    }
    created = await api.post("/api/v1/aliases", headers=h, json=body)
    assert created.status_code == 201
    alias = created.json()
    assert [t["weight"] for t in alias["targets"]] == [9, 1]

    assert (await api.post("/api/v1/aliases", headers=h, json=body)).status_code == 409
    patched = await api.patch(
        f"/api/v1/aliases/{alias['id']}", headers=h, json={"routing_policy": "priority"}
    )
    assert patched.json()["routing_policy"] == "priority"
    assert len((await api.get("/api/v1/aliases", headers=h)).json()) == 1
    assert (await api.delete(f"/api/v1/aliases/{alias['id']}", headers=h)).status_code == 204
    assert (await api.get(f"/api/v1/aliases/{alias['id']}", headers=h)).status_code == 404
    bad = await api.post("/api/v1/aliases", headers=h, json={**body, "targets": []})
    assert bad.status_code == 400


async def test_usage_and_metrics_endpoints(api: httpx.AsyncClient, world: World) -> None:
    world.db.usage.append(
        {
            "ts": world.clock.now() - timedelta(minutes=1),
            "project_id": world.project_id,
            "api_key_id": "key_1",
            "model_name": "chat",
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "status_code": 200,
        }
    )
    h = await headers(world, "viewer")
    [row] = (await api.get("/api/v1/usage", headers=h)).json()
    assert (row["group"], row["requests"], row["prompt_tokens"]) == ("chat", 1, 10)
    assert (await api.get("/api/v1/usage", headers=h, params={"group_by": "x"})).status_code == 400
    [metric] = (await api.get("/api/v1/metrics", headers=h)).json()
    assert metric["error_rate"] == 0.0
