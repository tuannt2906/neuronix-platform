"""Phase 2 exit scenario on real PostgreSQL and a real S3 server (RustFS).

Everything the platform does is exercised through its public surface: the management API over
ASGI, presigned URLs used by a plain HTTP client, and the worker's job runner.
"""

import hashlib
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.fakes.artifact_clients import HttpClient
from tests.s3_fixtures import S3Endpoint

from neuronix.api.app import create_app
from neuronix.api.deps import ApiServices
from neuronix.bootstrap.services import Built, build_services
from neuronix.config.secrets import EnvFileSecretProvider
from neuronix.config.settings import Settings
from neuronix.core.clock import SystemClock
from neuronix.database.engine import create_session_factory
from neuronix.database.uow import SqlUnitOfWork
from neuronix.models.adapters.hf import HuggingFaceHub
from neuronix.models.handlers import HubImportHandler, RegistrySyncHandler
from neuronix.models.service import ModelService, ModelServiceConfig
from neuronix.workers.job_queue import JobRunner

MIB = 1024 * 1024
PEPPER = "integration-pepper-0123456789"


@dataclass
class Env:
    api: httpx.AsyncClient
    built: Built
    runner: JobRunner
    engine: AsyncEngine
    admin_key: str
    project_id: str
    s3: S3Endpoint
    sessions: async_sessionmaker[AsyncSession]


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def settings_for(s3: S3Endpoint, registry: str = "none") -> Settings:
    return Settings(
        env="test",
        storage={
            "endpoint_url": s3.url,
            "public_endpoint_url": s3.public_url,
            "bucket": s3.bucket,
            "access_key_ref": "env://S3_KEY",
            "secret_key_ref": "env://S3_SECRET",
            "part_size_mib": 5,
        },
        registry={"backend": registry},
        hub={"endpoint_url": "http://hub.test"},
    )


@pytest.fixture
async def env(engine: AsyncEngine, s3_endpoint: S3Endpoint) -> AsyncIterator[Env]:
    sessions = create_session_factory(engine)
    provider = EnvFileSecretProvider(
        {
            "S3_KEY": s3_endpoint.access_key,
            "S3_SECRET": s3_endpoint.secret_key,
            "NEURONIX_API_KEY_PEPPER": PEPPER,
        }
    )
    settings = settings_for(s3_endpoint)
    built = await build_services(settings, provider, sessions, SystemClock())
    slug = f"proj-{os.urandom(3).hex()}"
    boot = await built.services.auth.bootstrap_admin(
        project_slug=slug, project_name=slug, admin_name="root"
    )
    app = create_app(settings=settings, readiness_checks={}, services=built.services)
    runner = JobRunner(
        uow_factory=lambda: SqlUnitOfWork(sessions),
        handlers={h.kind: h for h in built.handlers},
        clock=SystemClock(),
        worker_id="it",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        yield Env(
            client, built, runner, engine, boot.key.full_key, boot.project.id, s3_endpoint, sessions
        )


async def drain(runner: JobRunner) -> None:
    for _ in range(10):
        if await runner.run_once() == 0:
            return


async def one(engine: AsyncEngine, sql: str, **params: object) -> object:
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def make_version(env: Env, name: str, version: str = "1.0.0", **body: object) -> str:
    h = auth(env.admin_key)
    m = await env.api.post("/api/v1/models", headers=h, json={"name": name, "task": "chat"})
    assert m.status_code == 201, m.text
    v = await env.api.post(
        f"/api/v1/models/{m.json()['id']}/versions", headers=h, json={"version": version, **body}
    )
    assert v.status_code == 201, v.text
    return str(m.json()["id"])


async def test_multipart_upload_from_outside_the_network_to_ready(env: Env) -> None:
    h = auth(env.admin_key)
    model_id = await make_version(env, "llama", supported_engines=["vllm"])

    config = b'{"architectures": ["LlamaForCausalLM"]}'
    weights = os.urandom(11 * MIB)  # 3 parts at 5 MiB
    base = f"/api/v1/models/{model_id}/versions/1.0.0"
    init = await env.api.post(
        f"{base}/uploads",
        headers=h,
        json={
            "files": [
                {
                    "path": "config.json",
                    "size": len(config),
                    "sha256": hashlib.sha256(config).hexdigest(),
                },
                {
                    "path": "model.safetensors",
                    "size": len(weights),
                    "sha256": hashlib.sha256(weights).hexdigest(),
                },
            ]
        },
    )
    assert init.status_code == 201, init.text
    body = init.json()
    files = {f["path"]: f for f in body["files"]}
    assert files["config.json"]["mode"] == "single"
    assert files["model.safetensors"]["mode"] == "multipart"
    assert len(files["model.safetensors"]["parts"]) == 3

    client = HttpClient()  # a plain HTTP client, like curl: no platform credentials involved
    for url_host in (
        files["config.json"]["upload_url"],
        files["model.safetensors"]["parts"][0]["url"],
    ):
        assert url_host.startswith(env.s3.public_url)  # signed for the client-facing endpoint
    client.put(files["config.json"]["upload_url"], config)
    etags = []
    for part in files["model.safetensors"]["parts"]:
        n = part["part_number"]
        etags.append(
            {
                "part_number": n,
                "etag": client.put(part["url"], weights[(n - 1) * 5 * MIB : n * 5 * MIB]),
            }
        )

    done = await env.api.post(
        f"{base}/uploads/{body['upload_id']}/complete",
        headers=h,
        json={"files": [{"path": "model.safetensors", "parts": etags}]},
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "registering"  # checksums were declared: verification pending
    assert done.json()["size_bytes"] == len(config) + len(weights)

    await drain(env.runner)  # the worker verifies the sha256 of every announced file
    ver = (await env.api.get(base, headers=h)).json()
    assert ver["status"] == "ready"
    assert ver["artifact_uri"].endswith("/models/" + (await _slug(env)) + "/llama/1.0.0/")
    assert ver["artifact_digest"].startswith("sha256:")
    stored = await env.built.store.list(f"models/{await _slug(env)}/llama/1.0.0/")
    assert {o.key.rsplit("/", 1)[1]: o.size for o in stored} == {
        "config.json": len(config),
        "model.safetensors": len(weights),
    }
    # the version is now immutable
    again = await env.api.post(
        f"{base}/uploads", headers=h, json={"files": [{"path": "x", "size": 1}]}
    )
    assert again.status_code == 409


async def _slug(env: Env) -> str:
    return str(await one(env.engine, "SELECT slug FROM projects WHERE id = :i", i=env.project_id))


async def test_corrupted_upload_is_caught_by_the_verification_job(env: Env) -> None:
    h = auth(env.admin_key)
    model_id = await make_version(env, "corrupt")
    base = f"/api/v1/models/{model_id}/versions/1.0.0"
    claimed = b"what the client says it uploaded"
    init = (
        await env.api.post(
            f"{base}/uploads",
            headers=h,
            json={
                "files": [
                    {
                        "path": "a.bin",
                        "size": len(claimed),
                        "sha256": hashlib.sha256(claimed).hexdigest(),
                    }
                ]
            },
        )
    ).json()
    HttpClient().put(
        init["files"][0]["upload_url"], b"what was actually sent, same size!!"[: len(claimed)]
    )
    done = await env.api.post(f"{base}/uploads/{init['upload_id']}/complete", headers=h, json={})
    assert done.status_code == 200
    await drain(env.runner)
    ver = (await env.api.get(base, headers=h)).json()
    assert ver["status"] == "failed"
    assert "checksum mismatch" in ver["extra"]["error"]


async def test_size_mismatch_is_rejected_at_completion(env: Env) -> None:
    h = auth(env.admin_key)
    model_id = await make_version(env, "short")
    base = f"/api/v1/models/{model_id}/versions/1.0.0"
    init = (
        await env.api.post(
            f"{base}/uploads", headers=h, json={"files": [{"path": "a.bin", "size": 100}]}
        )
    ).json()
    HttpClient().put(init["files"][0]["upload_url"], b"only ten b")
    done = await env.api.post(f"{base}/uploads/{init['upload_id']}/complete", headers=h, json={})
    assert done.status_code == 400
    assert "size mismatch" in done.text
    assert (await env.api.get(base, headers=h)).json()["status"] == "failed"


async def test_upload_without_checksums_is_ready_immediately_and_syncs_the_registry(
    env: Env, engine: AsyncEngine
) -> None:
    class Recording:
        name = "recording"

        def __init__(self) -> None:
            self.seen: list[str] = []

        async def on_version_registered(self, info):  # type: ignore[no-untyped-def]
            self.seen.append(f"{info.project_slug}/{info.model_name}@{info.version}")
            return {"backend": "recording", "name": info.model_name, "version": "42"}

    registry = Recording()
    models = ModelService(
        uow_factory=lambda: SqlUnitOfWork(env.sessions),
        store=env.built.store,
        registry=registry,
        clock=SystemClock(),
        config=ModelServiceConfig(part_size_bytes=5 * MIB, registry_sync=True),
    )
    services = ApiServices(auth=env.built.services.auth, models=models)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_app(settings=Settings(), readiness_checks={}, services=services)
        ),
        base_url="http://api",
    )
    runner = JobRunner(
        uow_factory=lambda: SqlUnitOfWork(env.sessions),
        handlers={"registry_sync": RegistrySyncHandler(models)},
        clock=SystemClock(),
        worker_id="it-registry",
    )
    h = auth(env.admin_key)
    model_id = await make_version(env, "synced")  # created through the shared API; same database
    base = f"/api/v1/models/{model_id}/versions/1.0.0"
    init = (
        await client.post(
            f"{base}/uploads", headers=h, json={"files": [{"path": "a.txt", "size": 2}]}
        )
    ).json()
    HttpClient().put(init["files"][0]["upload_url"], b"ok")
    done = await client.post(f"{base}/uploads/{init['upload_id']}/complete", headers=h, json={})
    assert done.json()["status"] == "ready"

    assert (
        await one(
            engine, "SELECT count(*) FROM jobs WHERE kind = 'registry_sync' AND status = 'queued'"
        )
        >= 1
    )
    await drain(runner)
    ver = (await client.get(base, headers=h)).json()
    assert ver["registry_ref"] == {"backend": "recording", "name": "synced", "version": "42"}
    assert registry.seen == [f"{await _slug(env)}/synced@1.0.0"]

    await client.aclose()


async def test_hub_import_runs_as_a_background_job(env: Env) -> None:
    h = auth(env.admin_key)
    model_id = await make_version(env, "imported", "main")
    weights = os.urandom(300_000)
    listing = [
        {"type": "file", "path": "config.json", "size": 2},
        {
            "type": "file",
            "path": "w.safetensors",
            "size": 1,
            "lfs": {"oid": hashlib.sha256(weights).hexdigest(), "size": len(weights)},
        },
        {"type": "directory", "path": "onnx"},
    ]
    contents = {"config.json": b"{}", "w.safetensors": weights}

    def hub(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/models/org/repo/tree/main":
            assert request.headers["authorization"] == "Bearer hf_token"
            return httpx.Response(200, json=listing)
        name = request.url.path.removeprefix("/org/repo/resolve/main/")
        return (
            httpx.Response(200, content=contents[name]) if name in contents else httpx.Response(404)
        )

    hub_client = HuggingFaceHub(
        endpoint_url="http://hub.test",
        token="hf_token",
        client=httpx.AsyncClient(transport=httpx.MockTransport(hub), base_url="http://hub.test"),
    )
    runner = JobRunner(
        uow_factory=lambda: SqlUnitOfWork(env.sessions),
        handlers={"hub_import": HubImportHandler(env.built.services.models, hub_client)},
        clock=SystemClock(),
        worker_id="it-hub",
    )
    started = await env.api.post(
        f"/api/v1/models/{model_id}/versions/main/import", headers=h, json={"repo_id": "org/repo"}
    )
    assert started.status_code == 202
    await drain(runner)
    ver = (await env.api.get(f"/api/v1/models/{model_id}/versions/main", headers=h)).json()
    assert ver["status"] == "ready", ver
    assert ver["source"] == "hub"
    assert ver["source_ref"] == "org/repo@main"
    assert ver["size_bytes"] == len(weights) + 2
    store = env.built.store
    objects = await store.list(f"models/{await _slug(env)}/imported/main/")
    assert sorted(o.key.rsplit("/", 1)[1] for o in objects) == ["config.json", "w.safetensors"]


async def test_cross_project_access_is_denied_and_everything_is_audited(
    env: Env, engine: AsyncEngine
) -> None:
    h = auth(env.admin_key)
    model_id = await make_version(env, "private")
    other = await env.built.services.auth.bootstrap_admin(
        project_slug=f"other-{os.urandom(3).hex()}", project_name="o", admin_name="o"
    )
    # a project-admin of another project (not a platform admin) must not see this model
    created = await env.api.post(
        "/api/v1/api-keys",
        headers=h,
        json={
            "project_id": other.project.id,
            "service_account": "intruder",
            "role": "project-admin",
        },
    )
    assert created.status_code == 201, created.text
    intruder = auth(created.json()["key"])
    assert (await env.api.get(f"/api/v1/models/{model_id}", headers=intruder)).status_code == 403
    assert (await env.api.delete(f"/api/v1/models/{model_id}", headers=intruder)).status_code == 403
    listing = (await env.api.get("/api/v1/models", headers=intruder)).json()
    assert listing["items"] == []

    audit = (await env.api.get("/api/v1/audit-logs?limit=500", headers=h)).json()
    actions = {a["action"] for a in audit}
    assert {"model.create", "model_version.create", "api_key.create"} <= actions
    assert all(a["request_id"] for a in audit if a["action"] == "model.create")
    assert (await one(engine, "SELECT count(*) FROM audit_logs WHERE action = 'model.create'")) >= 1


async def test_secrets_are_never_stored_and_archiving_frees_the_name(
    env: Env, engine: AsyncEngine
) -> None:
    h = auth(env.admin_key)
    stored = await one(
        engine, "SELECT key_hmac FROM api_keys WHERE prefix = :p", p=env.admin_key.split("_")[2]
    )
    assert bytes(stored) != env.admin_key.encode()  # type: ignore[arg-type]
    assert len(bytes(stored)) == 32  # type: ignore[arg-type]
    dump = str(await one(engine, "SELECT json_agg(t)::text FROM (SELECT * FROM api_keys) t"))
    assert env.admin_key.rsplit("_", 1)[1] not in dump  # the 256-bit secret appears nowhere

    model_id = await make_version(env, "reusable")
    assert (
        await env.api.post("/api/v1/models", headers=h, json={"name": "reusable", "task": "chat"})
    ).status_code == 409
    assert (await env.api.delete(f"/api/v1/models/{model_id}", headers=h)).status_code == 204
    again = await env.api.post(
        "/api/v1/models", headers=h, json={"name": "reusable", "task": "chat"}
    )
    assert again.status_code == 201  # the partial unique index only covers active models
    assert (await env.api.get(f"/api/v1/models/{model_id}", headers=h)).json()["versions"][0][
        "status"
    ] == "archived"


async def test_database_enforces_unique_active_model_names(env: Env, engine: AsyncEngine) -> None:
    from sqlalchemy.exc import IntegrityError

    await make_version(env, "unique-name")
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO models (id, project_id, name, task) "
                    "VALUES ('mdl_dup', :p, 'unique-name', 'chat')"
                ),
                {"p": env.project_id},
            )
