"""The management API end to end over ASGI, with real services on in-memory repositories."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from tests.unit.world import World

from neuronix.api.app import create_app
from neuronix.api.deps import ApiServices
from neuronix.config.settings import Settings


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def api(world: World) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        settings=Settings(),
        readiness_checks={},
        services=ApiServices(auth=world.auth, models=world.models),
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        yield client


async def token_for(world: World, role: str = "developer", scopes: list[str] | None = None) -> str:
    from neuronix.security.domain import Role

    created = await world.auth.create_api_key(
        world.admin,
        project_id=world.project_id,
        service_account=f"{role}-x",
        role=Role(role),
        scopes=frozenset(scopes) if scopes else None,
    )
    return created.full_key


async def test_every_management_route_requires_authentication(api: httpx.AsyncClient) -> None:
    for method, path in [
        ("GET", "/api/v1/me"),
        ("GET", "/api/v1/models"),
        ("POST", "/api/v1/models"),
        ("GET", "/api/v1/models/mdl_x"),
        ("GET", "/api/v1/api-keys"),
        ("GET", "/api/v1/audit-logs"),
    ]:
        r = await api.request(method, path)
        assert r.status_code == 401, (method, path)
        assert r.headers["content-type"] == "application/problem+json"
        assert r.headers["www-authenticate"] == "Bearer"
        assert r.json()["code"] == "invalid_api_key"
    r = await api.get("/api/v1/me", headers=bearer("nx_test_" + "a" * 10 + "_" + "b" * 64))
    assert r.status_code == 401


async def test_me_reports_identity_roles_and_scopes(api: httpx.AsyncClient, world: World) -> None:
    r = await api.get("/api/v1/me", headers=bearer(await token_for(world, "viewer")))
    assert r.status_code == 200
    body = r.json()
    assert body["roles"] == ["viewer"]
    assert body["kind"] == "service"
    assert sorted(body["scopes"]) == ["inference", "management"]


async def test_model_lifecycle_through_the_api(api: httpx.AsyncClient, world: World) -> None:
    h = bearer(await token_for(world))
    created = await api.post("/api/v1/models", headers=h, json={"name": "llama", "task": "chat"})
    assert created.status_code == 201
    model = created.json()
    assert model["project_id"] == world.project_id

    dup = await api.post("/api/v1/models", headers=h, json={"name": "llama", "task": "chat"})
    assert dup.status_code == 409
    assert dup.json()["code"] == "conflict"

    bad = await api.post("/api/v1/models", headers=h, json={"name": "Bad Name", "task": "chat"})
    assert (bad.status_code, bad.json()["code"]) == (400, "invalid_request")
    wrong_task = await api.post("/api/v1/models", headers=h, json={"name": "x", "task": "nope"})
    assert wrong_task.status_code == 400
    assert wrong_task.json()["errors"][0]["loc"] == ["body", "task"]

    v = await api.post(
        f"/api/v1/models/{model['id']}/versions",
        headers=h,
        json={"version": "1.0.0", "supported_engines": ["vllm"], "context_length": 4096},
    )
    assert v.status_code == 201
    assert v.json()["status"] == "registering"

    detail = (await api.get(f"/api/v1/models/{model['id']}", headers=h)).json()
    assert [x["version"] for x in detail["versions"]] == ["1.0.0"]
    listing = (await api.get("/api/v1/models?task=chat", headers=h)).json()
    assert [m["name"] for m in listing["items"]] == ["llama"]
    one = await api.get(f"/api/v1/models/{model['id']}/versions/1.0.0", headers=h)
    assert one.json()["context_length"] == 4096
    assert (await api.get(f"/api/v1/models/{model['id']}/versions/9", headers=h)).status_code == 404
    assert (await api.get("/api/v1/models/mdl_missing", headers=h)).status_code == 404


async def test_rbac_is_enforced_on_the_wire(api: httpx.AsyncClient, world: World) -> None:
    dev, viewer = bearer(await token_for(world)), bearer(await token_for(world, "viewer"))
    model = (
        await api.post("/api/v1/models", headers=dev, json={"name": "m", "task": "chat"})
    ).json()
    denied = await api.post("/api/v1/models", headers=viewer, json={"name": "n", "task": "chat"})
    assert (denied.status_code, denied.json()["code"]) == (403, "permission_denied")
    assert (await api.get("/api/v1/models", headers=viewer)).status_code == 200
    assert (await api.delete(f"/api/v1/models/{model['id']}", headers=dev)).status_code == 403
    inference_only = bearer(await token_for(world, "developer", scopes=["inference"]))
    assert (await api.get("/api/v1/models", headers=inference_only)).status_code == 403
    assert (await api.get("/api/v1/audit-logs", headers=dev)).status_code == 403


async def test_upload_flow_over_http(api: httpx.AsyncClient, world: World) -> None:
    h = bearer(await token_for(world))
    m = (await api.post("/api/v1/models", headers=h, json={"name": "m", "task": "chat"})).json()
    await api.post(f"/api/v1/models/{m['id']}/versions", headers=h, json={"version": "1"})
    base = f"/api/v1/models/{m['id']}/versions/1/uploads"

    init = await api.post(
        base,
        headers=h,
        json={"files": [{"path": "a.json", "size": 3}, {"path": "w.bin", "size": 20}]},
    )
    assert init.status_code == 201
    body = init.json()
    by_path = {f["path"]: f for f in body["files"]}
    assert by_path["a.json"]["mode"] == "single"
    assert by_path["a.json"]["upload_url"]
    assert by_path["w.bin"]["mode"] == "multipart"
    assert [p["part_number"] for p in by_path["w.bin"]["parts"]] == [1, 2, 3]

    world.store.client_put_object("models/acme/m/1/a.json", b"{ }")
    upload_id = world.db.uploads[body["upload_id"]].files[1].upload_id
    assert upload_id
    etags = [
        {
            "part_number": n,
            "etag": world.store.client_put_part(upload_id, n, b"x" * (8 if n < 3 else 4)),
        }
        for n in (1, 2, 3)
    ]
    done = await api.post(
        f"{base}/{body['upload_id']}/complete",
        headers=h,
        json={"files": [{"path": "w.bin", "parts": etags}]},
    )
    assert done.status_code == 200
    assert done.json()["status"] == "ready"
    assert done.json()["size_bytes"] == 23

    again = await api.post(f"{base}/{body['upload_id']}/complete", headers=h, json={})
    assert again.status_code == 409


async def test_upload_abort_and_hub_import_endpoints(api: httpx.AsyncClient, world: World) -> None:
    h = bearer(await token_for(world))
    m = (await api.post("/api/v1/models", headers=h, json={"name": "m", "task": "chat"})).json()
    await api.post(f"/api/v1/models/{m['id']}/versions", headers=h, json={"version": "1"})
    init = (
        await api.post(
            f"/api/v1/models/{m['id']}/versions/1/uploads",
            headers=h,
            json={"files": [{"path": "w.bin", "size": 20}]},
        )
    ).json()
    gone = await api.delete(
        f"/api/v1/models/{m['id']}/versions/1/uploads/{init['upload_id']}", headers=h
    )
    assert gone.status_code == 204

    imported = await api.post(
        f"/api/v1/models/{m['id']}/versions/1/import",
        headers=h,
        json={"repo_id": "org/repo", "include": ["*.json"]},
    )
    assert imported.status_code == 202
    assert imported.json()["status"] == "importing"
    assert world.db.jobs[-1]["kind"] == "hub_import"


async def test_api_keys_endpoints_hide_the_secret_after_creation(
    api: httpx.AsyncClient, world: World
) -> None:
    from neuronix.security.api_keys import generate_api_key  # noqa: F401

    boot = await world.auth.bootstrap_admin(project_slug="p2", project_name="p2", admin_name="boss")
    admin = bearer(boot.key.full_key)
    created = await api.post(
        "/api/v1/api-keys",
        headers=admin,
        json={
            "name": "ci",
            "service_account": "ci-bot",
            "role": "developer",
            "scopes": ["management"],
            "expires_in_days": 30,
        },
    )
    assert created.status_code == 201
    secret = created.json()["key"]
    assert secret.startswith("nx_test_")
    key_id = created.json()["id"]

    listed = await api.get("/api/v1/api-keys", headers=admin)
    assert secret not in listed.text
    assert key_id in [k["id"] for k in listed.json()]
    assert all("key" not in k for k in listed.json())

    # the new key works, and is limited to what we gave it
    me = await api.get("/api/v1/me", headers=bearer(secret))
    assert me.json()["roles"] == ["developer"]
    assert me.json()["scopes"] == ["management"]

    assert (await api.delete(f"/api/v1/api-keys/{key_id}", headers=admin)).status_code == 204
    assert (await api.get("/api/v1/me", headers=bearer(secret))).status_code == 401
    assert (await api.delete("/api/v1/api-keys/key_missing", headers=admin)).status_code == 404


async def test_audit_log_endpoint_for_platform_admins(api: httpx.AsyncClient, world: World) -> None:
    boot = await world.auth.bootstrap_admin(project_slug="p3", project_name="p3", admin_name="a3")
    admin = bearer(boot.key.full_key)
    await api.post("/api/v1/models", headers=admin, json={"name": "audited", "task": "chat"})
    r = await api.get("/api/v1/audit-logs?action=model.create", headers=admin)
    assert r.status_code == 200
    rows: list[dict[str, Any]] = r.json()
    assert [x["action"] for x in rows] == ["model.create"]
    assert rows[0]["details"]["name"] == "audited"
    assert rows[0]["request_id"]  # tied to the request that caused it
    assert (await api.get("/api/v1/audit-logs?limit=0", headers=admin)).status_code == 400


async def test_openapi_documents_the_management_surface(api: httpx.AsyncClient) -> None:
    paths = (await api.get("/api/v1/openapi.json")).json()["paths"]
    for expected in [
        "/api/v1/models",
        "/api/v1/models/{model_id}/versions/{version}/uploads",
        "/api/v1/models/{model_id}/versions/{version}/uploads/{upload_id}/complete",
        "/api/v1/models/{model_id}/versions/{version}/import",
        "/api/v1/api-keys",
        "/api/v1/audit-logs",
        "/api/v1/me",
    ]:
        assert expected in paths, expected
