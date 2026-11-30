import hashlib

import pytest
from tests.unit.world import FakeHub, World

from neuronix.core.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from neuronix.models.domain import FileSpec, Task, UploadStatus, VersionSource, VersionStatus
from neuronix.models.ports import HubError
from neuronix.models.service import (
    JOB_ARTIFACT_VERIFY,
    JOB_HUB_IMPORT,
    JOB_REGISTRY_SYNC,
    ModelVersion,
)
from neuronix.registry.domain import CompletedPart


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def new_version(
    w: World, name: str = "llama", version: str = "1.0.0", **kw
) -> tuple[str, ModelVersion]:  # type: ignore[no-untyped-def]
    model = await w.models.create_model(w.dev, name=name, task=Task.CHAT)
    return model.id, await w.models.create_version(w.dev, model.id, version=version, **kw)


def job_kinds(w: World) -> list[str]:
    return [j["kind"] for j in w.db.jobs]


# ------------------------------------------------------------------ models
async def test_create_model_and_audit(world: World) -> None:
    m = await world.models.create_model(
        world.dev, name="llama", task=Task.CHAT, architecture="llama"
    )
    assert m.project_id == world.project_id
    assert "model.create" in world.db.actions()
    detail = await world.models.get_model(world.viewer, m.id)
    assert detail.model.name == "llama"
    assert detail.versions == []


async def test_viewer_cannot_write_and_other_projects_cannot_read(world: World) -> None:
    with pytest.raises(PermissionDeniedError):
        await world.models.create_model(world.viewer, name="x", task=Task.CHAT)
    m = await world.models.create_model(world.dev, name="x", task=Task.CHAT)
    with pytest.raises(PermissionDeniedError):
        await world.models.get_model(world.other_project_admin, m.id)
    with pytest.raises(NotFoundError):
        await world.models.get_model(world.dev, "mdl_missing")


async def test_duplicate_and_invalid_names(world: World) -> None:
    await world.models.create_model(world.dev, name="llama", task=Task.CHAT)
    with pytest.raises(ConflictError):
        await world.models.create_model(world.dev, name="llama", task=Task.CHAT)
    with pytest.raises(InvalidRequestError):
        await world.models.create_model(world.dev, name="Bad Name", task=Task.CHAT)
    # the same name is fine in another project
    await world.models.create_model(
        world.admin, name="llama", task=Task.CHAT, project_id=world.other_project_admin.project_id
    )


async def test_listing_is_project_scoped_and_paginated(world: World) -> None:
    for i in range(5):
        await world.models.create_model(world.dev, name=f"m{i}", task=Task.CHAT)
    await world.models.create_model(
        world.admin,
        name="theirs",
        task=Task.EMBEDDING,
        project_id=world.other_project_admin.project_id,
    )
    page1, cursor = await world.models.list_models(world.viewer, limit=2)
    page2, cursor2 = await world.models.list_models(world.viewer, limit=2, cursor=cursor)
    page3, cursor3 = await world.models.list_models(world.viewer, limit=2, cursor=cursor2)
    names = [m.name for m in [*page1, *page2, *page3]]
    assert names == [f"m{i}" for i in range(5)]
    assert cursor3 is None
    everything, _ = await world.models.list_models(world.admin)  # platform admin sees all projects
    assert len(everything) == 6
    by_task, _ = await world.models.list_models(world.admin, task="embedding")
    assert [m.name for m in by_task] == ["theirs"]
    with pytest.raises(PermissionDeniedError):
        await world.models.list_models(world.dev, project_id=world.other_project_admin.project_id)


async def test_archiving_frees_the_name_and_archives_versions(world: World) -> None:
    model_id, ver = await new_version(world)
    await world.models.archive_model(world.admin, model_id)
    assert world.db.versions[ver.id].status is VersionStatus.ARCHIVED
    listed, _ = await world.models.list_models(world.viewer)
    assert listed == []
    including, _ = await world.models.list_models(world.viewer, include_archived=True)
    assert len(including) == 1
    await world.models.create_model(world.dev, name="llama", task=Task.CHAT)  # name is free again
    with pytest.raises(ConflictError, match="archived"):
        await world.models.create_version(world.dev, model_id, version="2.0.0")


async def test_a_deployed_version_blocks_archiving(world: World) -> None:
    model_id, ver = await new_version(world)
    world.db.versions_in_use.add(ver.id)
    with pytest.raises(ConflictError) as info:
        await world.models.archive_model(world.admin, model_id)
    assert info.value.code == "version_in_use"
    assert info.value.details["version_ids"] == [ver.id]
    with pytest.raises(PermissionDeniedError):  # developers may not delete at all
        await world.models.archive_model(world.dev, model_id)


# ---------------------------------------------------------------- versions
async def test_version_metadata_and_validation(world: World) -> None:
    model_id, ver = await new_version(
        world,
        quantization="awq",
        context_length=8192,
        required_gpu_memory_gib=24.5,
        supported_engines=["vllm", "mock"],
        license="apache-2.0",
    )
    assert ver.status is VersionStatus.REGISTERING
    assert ver.supported_engines == ("vllm", "mock")
    with pytest.raises(ConflictError):
        await world.models.create_version(world.dev, model_id, version="1.0.0")
    with pytest.raises(InvalidRequestError):
        await world.models.create_version(
            world.dev, model_id, version="2", supported_engines=["nope"]
        )
    with pytest.raises(InvalidRequestError):
        await world.models.create_version(world.dev, model_id, version="3", context_length=0)
    with pytest.raises(InvalidRequestError, match="base_version_id"):
        await world.models.create_version(world.dev, model_id, version="4", adapter_type="lora")


async def test_lora_adapter_needs_a_base_in_the_same_project(world: World) -> None:
    model_id, base = await new_version(world, name="base")
    adapter = await world.models.create_version(
        world.dev, model_id, version="lora-1", adapter_type="lora", base_version_id=base.id
    )
    assert adapter.base_version_id == base.id
    foreign = await world.models.create_model(
        world.admin, name="foreign", task=Task.CHAT, project_id=world.other_project_admin.project_id
    )
    foreign_v = await world.models.create_version(world.admin, foreign.id, version="1")
    with pytest.raises(InvalidRequestError, match="base_version_id"):
        await world.models.create_version(
            world.dev, model_id, version="lora-2", adapter_type="lora", base_version_id=foreign_v.id
        )


# ----------------------------------------------------------------- uploads
async def test_single_file_upload_makes_the_version_ready(world: World) -> None:
    model_id, _ = await new_version(world)
    init = await world.models.init_upload(
        world.dev, model_id, "1.0.0", [FileSpec("config.json", 5), FileSpec("tok/vocab.txt", 3)]
    )
    assert {f.mode for f in init.files} == {"single"}
    for f, payload in zip(init.files, (b"hello", b"abc"), strict=True):
        assert f.single_url is not None
        world.store.client_put_object(f.single_url.removeprefix("memory://test-bucket/"), payload)
    ver = await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})
    assert ver.status is VersionStatus.READY
    assert ver.size_bytes == 8
    assert ver.artifact_uri == "s3://test-bucket/models/acme/llama/1.0.0/"
    assert ver.artifact_digest is not None
    assert ver.artifact_digest.startswith("sha256:")
    assert job_kinds(world) == [JOB_REGISTRY_SYNC]
    assert world.db.uploads[init.session.id].status is UploadStatus.COMPLETED
    assert {"model_upload.init", "model_upload.complete"} <= set(world.db.actions())


async def test_multipart_upload_with_etag_verification(world: World) -> None:
    model_id, _ = await new_version(world)
    payload = b"0123456789ABCDEFGHIJ"  # 20 bytes, part size 8 -> 3 parts
    init = await world.models.init_upload(
        world.dev, model_id, "1.0.0", [FileSpec("weights.bin", len(payload))]
    )
    (f,) = init.files
    assert f.mode == "multipart"
    assert [n for n, _ in f.parts] == [1, 2, 3]
    session = world.db.uploads[init.session.id]
    upload_id = session.files[0].upload_id
    assert upload_id is not None
    etags = [
        CompletedPart(n, world.store.client_put_part(upload_id, n, payload[(n - 1) * 8 : n * 8]))
        for n in (1, 2, 3)
    ]
    ver = await world.models.complete_upload(
        world.dev, model_id, "1.0.0", init.session.id, {"weights.bin": etags}
    )
    assert ver.status is VersionStatus.READY
    key = "models/acme/llama/1.0.0/weights.bin"
    assert world.store.objects[key] == payload


@pytest.mark.parametrize(
    "parts",
    [[1, 2], [1, 3], [1, 2, 3, 4], []],
    ids=["missing-last", "gap", "extra", "none"],
)
async def test_incomplete_part_lists_are_rejected(world: World, parts: list[int]) -> None:
    model_id, _ = await new_version(world)
    init = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("w.bin", 20)])
    upload_id = world.db.uploads[init.session.id].files[0].upload_id
    assert upload_id
    for n in (1, 2, 3):
        world.store.client_put_part(upload_id, n, b"x" * 8)
    supplied = [CompletedPart(n, "e") for n in parts]
    with pytest.raises(InvalidRequestError, match="parts"):
        await world.models.complete_upload(
            world.dev, model_id, "1.0.0", init.session.id, {"w.bin": supplied}
        )


async def test_missing_file_and_size_mismatch(world: World) -> None:
    model_id, ver = await new_version(world)
    init = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("a.txt", 5)])
    with pytest.raises(InvalidRequestError, match="not uploaded"):
        await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})
    world.store.client_put_object("models/acme/llama/1.0.0/a.txt", b"12")  # announced 5
    with pytest.raises(InvalidRequestError, match="size mismatch"):
        await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})
    failed = world.db.versions[ver.id]
    assert failed.status is VersionStatus.FAILED
    assert "size mismatch" in failed.extra["error"]
    assert world.db.uploads[init.session.id].status is UploadStatus.FAILED


async def test_upload_input_validation(world: World) -> None:
    model_id, _ = await new_version(world)
    bad_sets = [
        [],
        [FileSpec("a", 1), FileSpec("a", 2)],
        [FileSpec("../escape", 1)],
        [FileSpec("/abs", 1)],
        [FileSpec("ok", -1)],
        [FileSpec("ok", 1, "nothex")],
    ]
    for files in bad_sets:
        with pytest.raises(InvalidRequestError):
            await world.models.init_upload(world.dev, model_id, "1.0.0", files)
    with pytest.raises(PermissionDeniedError):
        await world.models.init_upload(world.viewer, model_id, "1.0.0", [FileSpec("a", 1)])
    with pytest.raises(NotFoundError):
        await world.models.init_upload(world.dev, model_id, "9.9.9", [FileSpec("a", 1)])


async def test_restarting_an_upload_aborts_the_previous_one(world: World) -> None:
    model_id, _ = await new_version(world)
    first = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("w.bin", 20)])
    first_upload = world.db.uploads[first.session.id].files[0].upload_id
    assert first_upload in world.store.uploads
    second = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("w.bin", 20)])
    assert first_upload not in world.store.uploads  # S3 multipart aborted
    assert world.db.uploads[first.session.id].status is UploadStatus.ABORTED
    with pytest.raises(ConflictError, match="aborted"):
        await world.models.complete_upload(world.dev, model_id, "1.0.0", first.session.id, {})
    assert second.session.id != first.session.id


async def test_expired_and_aborted_sessions_cannot_complete(world: World) -> None:
    model_id, _ = await new_version(world)
    init = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("a", 1)])
    world.clock.advance(3601)
    with pytest.raises(ConflictError, match="expired"):
        await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})
    again = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("w.bin", 20)])
    await world.models.abort_upload(world.dev, model_id, "1.0.0", again.session.id)
    await world.models.abort_upload(world.dev, model_id, "1.0.0", again.session.id)  # idempotent
    assert not world.store.uploads
    with pytest.raises(NotFoundError):
        await world.models.abort_upload(world.dev, model_id, "1.0.0", "upl_missing")


async def test_ready_versions_are_immutable(world: World) -> None:
    model_id, _ = await new_version(world)
    init = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("a", 1)])
    world.store.client_put_object("models/acme/llama/1.0.0/a", b"x")
    await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})
    with pytest.raises(ConflictError, match="immutable"):
        await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("a", 1)])
    with pytest.raises(ConflictError):
        await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})


async def test_declared_checksums_defer_readiness_to_a_verification_job(world: World) -> None:
    model_id, ver = await new_version(world)
    data = b"hello"
    init = await world.models.init_upload(
        world.dev, model_id, "1.0.0", [FileSpec("a.txt", 5, sha(data).upper())]
    )
    world.store.client_put_object("models/acme/llama/1.0.0/a.txt", data)
    updated = await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})
    assert updated.status is VersionStatus.REGISTERING
    assert job_kinds(world) == [JOB_ARTIFACT_VERIFY]

    await world.models.verify_artifacts(ver.id)
    done = world.db.versions[ver.id]
    assert done.status is VersionStatus.READY
    assert "pending_verification" not in done.extra
    assert job_kinds(world)[-1] == JOB_REGISTRY_SYNC


async def test_checksum_mismatch_fails_the_version(world: World) -> None:
    model_id, ver = await new_version(world)
    init = await world.models.init_upload(
        world.dev, model_id, "1.0.0", [FileSpec("a.txt", 5, sha(b"other"))]
    )
    world.store.client_put_object("models/acme/llama/1.0.0/a.txt", b"hello")
    await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})
    await world.models.verify_artifacts(ver.id)
    failed = world.db.versions[ver.id]
    assert failed.status is VersionStatus.FAILED
    assert "checksum mismatch" in failed.extra["error"]
    await world.models.verify_artifacts(ver.id)  # already terminal: a no-op, not an error


# --------------------------------------------------------------- hub import
async def run_import(world: World, hub: FakeHub, version: ModelVersion, **kw) -> None:  # type: ignore[no-untyped-def]
    await world.models.run_hub_import(
        version_id=version.id,
        repo_id="org/repo",
        revision="main",
        include=kw.get("include", []),
        hub=hub,
    )


async def test_hub_import_streams_files_into_the_store(world: World) -> None:
    model_id, ver = await new_version(world, source=VersionSource.HUB)
    job_id = await world.models.start_hub_import(
        world.dev, model_id, "1.0.0", repo_id="org/repo", revision="v1", include=["*.json"]
    )
    assert job_id == ver.id
    assert job_kinds(world) == [JOB_HUB_IMPORT]
    assert world.db.jobs[0]["payload"]["include"] == ["*.json"]
    stored = world.db.versions[ver.id]
    assert (stored.source, stored.source_ref) == (VersionSource.HUB, "org/repo@v1")
    with pytest.raises(ConflictError, match="already running"):
        await world.models.start_hub_import(world.dev, model_id, "1.0.0", repo_id="org/repo")

    weights = b"w" * 30
    hub = FakeHub(
        files={"config.json": b'{"x":1}', "model.safetensors": weights, "tok.json": b"{}"},
        sha={"model.safetensors": sha(weights)},
    )
    await run_import(world, hub, ver, include=["*.json"])
    done = world.db.versions[ver.id]
    assert done.status is VersionStatus.READY
    assert set(world.store.objects) == {
        "models/acme/llama/1.0.0/config.json",
        "models/acme/llama/1.0.0/tok.json",
    }
    assert done.size_bytes == 9
    assert job_kinds(world)[-1] == JOB_REGISTRY_SYNC

    await run_import(world, hub, done)  # job retried after success: idempotent no-op
    assert world.db.versions[ver.id].status is VersionStatus.READY


async def test_hub_import_detects_corruption_and_missing_content(world: World) -> None:
    _, ver = await new_version(world, name="a", source=VersionSource.HUB)
    await run_import(world, FakeHub(files={"w": b"data"}, sha={"w": sha(b"different")}), ver)
    assert "checksum mismatch" in world.db.versions[ver.id].extra["error"]

    _, ver2 = await new_version(world, name="b", source=VersionSource.HUB)
    await run_import(world, FakeHub(files={"w": b"data"}, sizes_lie={"w"}), ver2)
    assert "size mismatch" in world.db.versions[ver2.id].extra["error"]

    _, ver3 = await new_version(world, name="c", source=VersionSource.HUB)
    await run_import(world, FakeHub(files={"w.bin": b"x"}), ver3, include=["*.json"])
    assert "no files matched" in world.db.versions[ver3.id].extra["error"]


async def test_hub_errors_retry_or_fail_depending_on_their_kind(world: World) -> None:
    _, ver = await new_version(world, source=VersionSource.HUB)
    transient = FakeHub(error=HubError("503 from hub", retryable=True))
    with pytest.raises(HubError):  # raised so the job queue retries with backoff
        await run_import(world, transient, ver)
    assert world.db.versions[ver.id].status is VersionStatus.REGISTERING

    await run_import(world, FakeHub(error=HubError("repo not found", retryable=False)), ver)
    failed = world.db.versions[ver.id]
    assert failed.status is VersionStatus.FAILED
    assert failed.extra["error"] == "repo not found"


# ---------------------------------------------------------- registry mirror
async def test_registry_sync_records_the_reference_and_is_idempotent(world: World) -> None:
    model_id, ver = await new_version(world)
    init = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("a", 1)])
    world.store.client_put_object("models/acme/llama/1.0.0/a", b"x")
    await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})

    await world.models.sync_registry(ver.id)
    assert world.db.versions[ver.id].registry_ref == {
        "backend": "recording",
        "name": "llama",
        "version": "1",
    }
    (call,) = world.registry.calls
    assert (call.project_slug, call.model_name, call.version) == ("acme", "llama", "1.0.0")
    assert call.tags["neuronix_version_id"] == ver.id
    await world.models.sync_registry(ver.id)  # already mirrored
    assert len(world.registry.calls) == 1


async def test_registry_failures_propagate_so_the_job_retries(world: World) -> None:
    model_id, ver = await new_version(world)
    init = await world.models.init_upload(world.dev, model_id, "1.0.0", [FileSpec("a", 1)])
    world.store.client_put_object("models/acme/llama/1.0.0/a", b"x")
    await world.models.complete_upload(world.dev, model_id, "1.0.0", init.session.id, {})
    world.registry.fail = True
    with pytest.raises(RuntimeError):
        await world.models.sync_registry(ver.id)
    assert world.db.versions[ver.id].registry_ref is None
    await world.models.sync_registry("ver_missing")  # unknown version: nothing to do
