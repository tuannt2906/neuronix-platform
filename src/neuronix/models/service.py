"""Model management use cases (see docs/architecture/component-design.md section 4)."""

import fnmatch
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from neuronix.core.clock import Clock
from neuronix.core.errors import ConflictError, InvalidRequestError, NotFoundError
from neuronix.core.ids import new_id
from neuronix.core.pagination import decode_cursor, encode_cursor
from neuronix.models.domain import (
    MAX_FILES_PER_VERSION,
    Approval,
    ApprovalStatus,
    FileSpec,
    Model,
    ModelVersion,
    Task,
    UploadFile,
    UploadSession,
    UploadStatus,
    VersionSource,
    VersionStatus,
    plan_parts,
    validate_engines,
    validate_environment,
    validate_model_name,
    validate_sha256,
    validate_version,
)
from neuronix.models.ports import HubClient, HubError, ModelsUnitOfWork
from neuronix.registry.domain import (
    CompletedPart,
    RegistrationInfo,
    artifact_key,
    artifact_prefix,
    manifest_digest,
)
from neuronix.registry.ports import ArtifactStore, RegistryBackend
from neuronix.security.domain import Action, Principal
from neuronix.security.service import Authorizer, write_audit

JOB_HUB_IMPORT = "hub_import"
JOB_ARTIFACT_VERIFY = "artifact_verify"
JOB_REGISTRY_SYNC = "registry_sync"


@dataclass(frozen=True, slots=True)
class ModelServiceConfig:
    part_size_bytes: int
    presign_ttl_seconds: int = 3600
    upload_ttl_seconds: int = 24 * 3600
    registry_sync: bool = False
    job_max_attempts: int = 5


@dataclass(frozen=True, slots=True)
class FileUrls:
    path: str
    mode: str
    part_size: int
    single_url: str | None = None
    parts: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class UploadInit:
    session: UploadSession
    files: tuple[FileUrls, ...]


@dataclass(frozen=True, slots=True)
class ModelDetail:
    model: Model
    versions: list[ModelVersion]


class ModelService:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], ModelsUnitOfWork],
        store: ArtifactStore,
        registry: RegistryBackend,
        clock: Clock,
        config: ModelServiceConfig,
        authorizer: Authorizer | None = None,
    ) -> None:
        self._uow = uow_factory
        self._store = store
        self._registry = registry
        self._clock = clock
        self._cfg = config
        self._authz = authorizer or Authorizer()

    # ------------------------------------------------------------------ models
    async def create_model(
        self,
        actor: Principal,
        *,
        name: str,
        task: Task,
        project_id: str | None = None,
        architecture: str | None = None,
        framework: str | None = None,
        description: str | None = None,
    ) -> Model:
        project_id = project_id or actor.project_id
        self._authz.require(actor, Action.MODEL_WRITE, project_id)
        validate_model_name(name)
        async with self._uow() as uow:
            if await uow.projects.get(project_id) is None:
                raise NotFoundError("project not found")
            if await uow.models.get_active_by_name(project_id, name) is not None:
                raise ConflictError(f"model {name!r} already exists in this project")
            model = Model(
                id=new_id("mdl"),
                project_id=project_id,
                name=name,
                task=task,
                created_at=self._clock.now(),
                architecture=architecture,
                framework=framework,
                description=description,
            )
            await uow.models.add(model)
            await write_audit(
                uow,
                self._clock,
                actor,
                "model.create",
                resource_type="model",
                resource_id=model.id,
                project_id=project_id,
                details={"name": name, "task": task.value},
            )
            await uow.commit()
        return model

    async def list_models(
        self,
        actor: Principal,
        *,
        project_id: str | None = None,
        task: str | None = None,
        name: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
        cursor: str | None = None,
    ) -> tuple[list[Model], str | None]:
        scope = project_id or (None if actor.is_platform_admin else actor.project_id)
        self._authz.require(actor, Action.MODEL_READ, scope or actor.project_id)
        after = decode_cursor(cursor).get("after") if cursor else None
        async with self._uow() as uow:
            rows = await uow.models.list(
                project_id=scope,
                task=task,
                name=name,
                include_archived=include_archived,
                limit=limit + 1,
                after_id=after,
            )
        page, more = rows[:limit], len(rows) > limit
        return page, encode_cursor({"after": page[-1].id}) if more and page else None

    async def get_model(self, actor: Principal, model_id: str) -> ModelDetail:
        async with self._uow() as uow:
            model = await self._load_model(uow, actor, model_id, Action.MODEL_READ)
            return ModelDetail(model, await uow.versions.list_for_model(model_id))

    async def archive_model(self, actor: Principal, model_id: str) -> None:
        async with self._uow() as uow:
            model = await self._load_model(uow, actor, model_id, Action.MODEL_DELETE)
            versions = await uow.versions.list_for_model(model_id)
            busy = await uow.versions.in_use([v.id for v in versions])
            if busy:
                raise ConflictError(
                    "a version of this model is deployed",
                    code="version_in_use",
                    details={"version_ids": busy},
                )
            now = self._clock.now()
            await uow.models.archive(model_id, now)
            for version in versions:
                if version.status is not VersionStatus.ARCHIVED:
                    await uow.versions.update(replace(version, status=VersionStatus.ARCHIVED))
            await write_audit(
                uow,
                self._clock,
                actor,
                "model.archive",
                resource_type="model",
                resource_id=model_id,
                project_id=model.project_id,
            )
            await uow.commit()

    # ---------------------------------------------------------------- versions
    async def create_version(
        self,
        actor: Principal,
        model_id: str,
        *,
        version: str,
        source: VersionSource = VersionSource.UPLOAD,
        format: str | None = None,
        quantization: str | None = None,
        context_length: int | None = None,
        required_gpu_memory_gib: float | None = None,
        supported_engines: list[str] | None = None,
        base_version_id: str | None = None,
        adapter_type: str | None = None,
        license: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> ModelVersion:
        validate_version(version)
        engines = validate_engines(supported_engines or [])
        if adapter_type not in (None, "lora"):
            raise InvalidRequestError("adapter_type must be 'lora' when set")
        if adapter_type and not base_version_id:
            raise InvalidRequestError("a LoRA adapter needs base_version_id")
        if context_length is not None and context_length < 1:
            raise InvalidRequestError("context_length must be positive")
        if required_gpu_memory_gib is not None and required_gpu_memory_gib <= 0:
            raise InvalidRequestError("required_gpu_memory_gib must be positive")
        async with self._uow() as uow:
            model = await self._load_model(uow, actor, model_id, Action.MODEL_WRITE)
            if model.archived_at is not None:
                raise ConflictError("model is archived")
            if await uow.versions.get(model_id, version) is not None:
                raise ConflictError(f"version {version!r} already exists")
            if base_version_id:
                base = await uow.versions.get_by_id(base_version_id)
                base_model = await uow.models.get(base.model_id) if base else None
                if base is None or base_model is None or base_model.project_id != model.project_id:
                    raise InvalidRequestError("base_version_id not found in this project")
            created = ModelVersion(
                id=new_id("ver"),
                model_id=model_id,
                version=version,
                status=VersionStatus.REGISTERING,
                source=source,
                created_at=self._clock.now(),
                format=format,
                quantization=quantization,
                context_length=context_length,
                required_gpu_memory_gib=required_gpu_memory_gib,
                supported_engines=engines,
                base_version_id=base_version_id,
                adapter_type=adapter_type,
                license=license,
                extra=dict(extra or {}),
            )
            await uow.versions.add(created)
            await write_audit(
                uow,
                self._clock,
                actor,
                "model_version.create",
                resource_type="model_version",
                resource_id=created.id,
                project_id=model.project_id,
                details={"model": model.name, "version": version},
            )
            await uow.commit()
        return created

    async def get_version(self, actor: Principal, model_id: str, version: str) -> ModelVersion:
        async with self._uow() as uow:
            await self._load_model(uow, actor, model_id, Action.MODEL_READ)
            found = await uow.versions.get(model_id, version)
        if found is None:
            raise NotFoundError("version not found")
        return found

    async def decide_approval(
        self,
        actor: Principal,
        model_id: str,
        version: str,
        environment: str,
        decision: ApprovalStatus,
    ) -> Approval:
        """Approve or reject a ready version for an environment. Clusters of an environment listed
        in ``approvals.required_environments`` only run versions approved for it."""
        validate_environment(environment)
        async with self._uow() as uow:
            model = await self._load_model(uow, actor, model_id, Action.APPROVAL_WRITE)
            found = await uow.versions.get(model_id, version)
            if found is None:
                raise NotFoundError("version not found")
            if found.status is not VersionStatus.READY:
                raise ConflictError(f"version is {found.status.value}, not ready")
            approval = Approval(found.id, environment, decision, actor.id, self._clock.now())
            await uow.versions.set_approval(approval)
            await write_audit(
                uow,
                self._clock,
                actor,
                f"version.{decision.value}",
                resource_type="model_version",
                resource_id=found.id,
                project_id=model.project_id,
                details={"environment": environment, "model": model.name, "version": version},
            )
            await uow.commit()
        return approval

    async def list_approvals(self, actor: Principal, model_id: str, version: str) -> list[Approval]:
        async with self._uow() as uow:
            await self._load_model(uow, actor, model_id, Action.MODEL_READ)
            found = await uow.versions.get(model_id, version)
            if found is None:
                raise NotFoundError("version not found")
            return await uow.versions.list_approvals(found.id)

    async def list_versions(self, actor: Principal, model_id: str) -> list[ModelVersion]:
        return (await self.get_model(actor, model_id)).versions

    # ----------------------------------------------------------------- uploads
    async def init_upload(
        self, actor: Principal, model_id: str, version: str, files: list[FileSpec]
    ) -> UploadInit:
        if not files or len(files) > MAX_FILES_PER_VERSION:
            raise InvalidRequestError(f"announce between 1 and {MAX_FILES_PER_VERSION} files")
        paths = [f.path for f in files]
        if len(set(paths)) != len(paths):
            raise InvalidRequestError("duplicate file paths")
        now = self._clock.now()
        part = self._cfg.part_size_bytes
        async with self._uow() as uow:
            model = await self._load_model(uow, actor, model_id, Action.MODEL_WRITE)
            ver = await self._require_registering(uow, model, version)
            if ver.source is not VersionSource.UPLOAD:
                raise ConflictError("this version is not created for direct upload")
            project = await uow.projects.get(model.project_id)
            assert project is not None
            for old in await uow.uploads.list_open_for_version(ver.id):  # a restarted upload
                await self._abort_files(old)
                await uow.uploads.update(replace(old, status=UploadStatus.ABORTED))
            planned: list[UploadFile] = []
            urls: list[FileUrls] = []
            ttl = self._cfg.presign_ttl_seconds
            for spec in files:
                key = artifact_key(project.slug, model.name, ver.version, spec.path)
                sha = validate_sha256(spec.sha256)
                mode, count = plan_parts(spec.size, part)
                if mode == "single":
                    planned.append(UploadFile(spec.path, key, spec.size, mode, 1, sha))
                    urls.append(
                        FileUrls(
                            spec.path, mode, part, single_url=self._store.presign_put(key, ttl)
                        )
                    )
                    continue
                upload_id = await self._store.init_multipart(key)
                planned.append(UploadFile(spec.path, key, spec.size, mode, count, sha, upload_id))
                urls.append(
                    FileUrls(
                        spec.path,
                        mode,
                        part,
                        parts=tuple(
                            (n, self._store.presign_part(key, upload_id, n, ttl))
                            for n in range(1, count + 1)
                        ),
                    )
                )
            session = UploadSession(
                id=new_id("upl"),
                version_id=ver.id,
                status=UploadStatus.OPEN,
                files=tuple(planned),
                expires_at=now + timedelta(seconds=self._cfg.upload_ttl_seconds),
                created_by=actor.id,
            )
            await uow.uploads.add(session)
            await write_audit(
                uow,
                self._clock,
                actor,
                "model_upload.init",
                resource_type="model_version",
                resource_id=ver.id,
                project_id=model.project_id,
                details={"files": len(files), "upload_id": session.id},
            )
            await uow.commit()
        return UploadInit(session, tuple(urls))

    async def complete_upload(
        self,
        actor: Principal,
        model_id: str,
        version: str,
        upload_id: str,
        parts: dict[str, list[CompletedPart]],
    ) -> ModelVersion:
        async with self._uow() as uow:
            model = await self._load_model(uow, actor, model_id, Action.MODEL_WRITE)
            ver = await self._require_registering(uow, model, version)
            session = await uow.uploads.get(upload_id)
            if session is None or session.version_id != ver.id:
                raise NotFoundError("upload not found")
            if session.status is not UploadStatus.OPEN:
                raise ConflictError(f"upload is {session.status.value}")
            if session.expires_at <= self._clock.now():
                raise ConflictError("upload session expired; start a new upload")

            for f in session.files:
                if f.mode != "multipart":
                    continue
                supplied = sorted(parts.get(f.path, []), key=lambda p: p.part_number)
                if [p.part_number for p in supplied] != list(range(1, f.part_count + 1)):
                    raise InvalidRequestError(f"parts for {f.path!r} must be 1..{f.part_count}")
                assert f.upload_id is not None
                await self._store.complete_multipart(f.key, f.upload_id, supplied)

            for f in session.files:  # trust nothing the client says: ask the store
                info = await self._store.stat(f.key)
                if info is None:
                    raise InvalidRequestError(f"file not uploaded: {f.path!r}")
                if info.size != f.size:
                    await self._fail_version(uow, ver, session, f"size mismatch for {f.path!r}")
                    await uow.commit()
                    raise InvalidRequestError(
                        f"size mismatch for {f.path!r}: announced {f.size}, stored {info.size}"
                    )

            digest = manifest_digest((f.path, f.size, f.sha256) for f in session.files)
            declared = [
                {"path": f.path, "key": f.key, "sha256": f.sha256}
                for f in session.files
                if f.sha256
            ]
            total = sum(f.size for f in session.files)
            updated = replace(
                ver,
                size_bytes=total,
                artifact_digest=digest,
                artifact_uri=self._store.uri(
                    artifact_prefix(await self._slug(uow, model), model.name, ver.version)
                ),
            )
            if declared:  # checksums announced: verify in the background before 'ready'
                updated = replace(updated, extra={**ver.extra, "pending_verification": declared})
                await uow.jobs.enqueue(
                    JOB_ARTIFACT_VERIFY,
                    {"version_id": ver.id},
                    now=self._clock.now(),
                    max_attempts=self._cfg.job_max_attempts,
                )
            else:
                updated = replace(updated, status=VersionStatus.READY)
                await self._enqueue_registry_sync(uow, ver.id)
            await uow.versions.update(updated)
            await uow.uploads.update(replace(session, status=UploadStatus.COMPLETED))
            await write_audit(
                uow,
                self._clock,
                actor,
                "model_upload.complete",
                resource_type="model_version",
                resource_id=ver.id,
                project_id=model.project_id,
                details={"status": updated.status.value, "size_bytes": total},
            )
            await uow.commit()
        return updated

    async def abort_upload(
        self, actor: Principal, model_id: str, version: str, upload_id: str
    ) -> None:
        async with self._uow() as uow:
            model = await self._load_model(uow, actor, model_id, Action.MODEL_WRITE)
            ver = await self._require_registering(uow, model, version)
            session = await uow.uploads.get(upload_id)
            if session is None or session.version_id != ver.id:
                raise NotFoundError("upload not found")
            if session.status is UploadStatus.OPEN:
                await self._abort_files(session)
                await uow.uploads.update(replace(session, status=UploadStatus.ABORTED))
                await write_audit(
                    uow,
                    self._clock,
                    actor,
                    "model_upload.abort",
                    resource_type="model_version",
                    resource_id=ver.id,
                    project_id=model.project_id,
                    details={"upload_id": upload_id},
                )
                await uow.commit()

    # -------------------------------------------------------------- hub import
    async def start_hub_import(
        self,
        actor: Principal,
        model_id: str,
        version: str,
        *,
        repo_id: str,
        revision: str = "main",
        include: list[str] | None = None,
    ) -> str:
        if not repo_id or "\n" in repo_id:
            raise InvalidRequestError("repo_id is required")
        async with self._uow() as uow:
            model = await self._load_model(uow, actor, model_id, Action.MODEL_WRITE)
            ver = await self._require_registering(uow, model, version)
            if ver.extra.get("import_started"):
                raise ConflictError("an import is already running for this version")
            await uow.versions.update(
                replace(
                    ver,
                    source=VersionSource.HUB,
                    source_ref=f"{repo_id}@{revision}",
                    extra={**ver.extra, "import_started": True},
                )
            )
            await uow.jobs.enqueue(
                JOB_HUB_IMPORT,
                {
                    "version_id": ver.id,
                    "repo_id": repo_id,
                    "revision": revision,
                    "include": include or [],
                },
                now=self._clock.now(),
                max_attempts=self._cfg.job_max_attempts,
            )
            await write_audit(
                uow,
                self._clock,
                actor,
                "model_version.import",
                resource_type="model_version",
                resource_id=ver.id,
                project_id=model.project_id,
                details={"repo_id": repo_id, "revision": revision},
            )
            await uow.commit()
        return ver.id

    async def run_hub_import(
        self, *, version_id: str, repo_id: str, revision: str, include: list[str], hub: HubClient
    ) -> None:
        """Job body: stream every file from the hub into the artifact store. Idempotent."""
        async with self._uow() as uow:
            ver = await uow.versions.get_by_id(version_id)
            if ver is None or ver.status is not VersionStatus.REGISTERING:
                return
            model = await uow.models.get(ver.model_id)
            assert model is not None
            slug = await self._slug(uow, model)
        try:
            listed = await hub.list_files(repo_id, revision)
            if include:
                listed = [f for f in listed if any(fnmatch.fnmatch(f.path, p) for p in include)]
            if not listed:
                return await self._fail_import(ver, "no files matched in the hub repository")
            stored: list[tuple[str, int, str | None]] = []
            for f in listed:
                key = artifact_key(slug, model.name, ver.version, f.path)
                info = await self._store.put_stream(key, hub.open_file(repo_id, revision, f.path))
                if f.size and info.size != f.size:
                    return await self._fail_import(ver, f"size mismatch for {f.path!r}")
                if f.sha256 and info.sha256 != f.sha256:
                    return await self._fail_import(ver, f"checksum mismatch for {f.path!r}")
                stored.append((f.path, info.size, info.sha256))
        except HubError as exc:
            if exc.retryable:
                raise
            return await self._fail_import(ver, str(exc))
        async with self._uow() as uow:
            current = await uow.versions.get_by_id(version_id)
            if current is None or current.status is not VersionStatus.REGISTERING:
                return
            await uow.versions.update(
                replace(
                    current,
                    status=VersionStatus.READY,
                    size_bytes=sum(s for _, s, _ in stored),
                    artifact_digest=manifest_digest(stored),
                    artifact_uri=self._store.uri(artifact_prefix(slug, model.name, ver.version)),
                )
            )
            await self._enqueue_registry_sync(uow, version_id)
            await write_audit(
                uow,
                self._clock,
                None,
                "model_version.ready",
                resource_type="model_version",
                resource_id=version_id,
                project_id=model.project_id,
                details={"files": len(stored), "via": "hub"},
            )
            await uow.commit()

    async def verify_artifacts(self, version_id: str) -> None:
        """Job body: hash every file with a declared sha256 and compare."""
        async with self._uow() as uow:
            ver = await uow.versions.get_by_id(version_id)
            if ver is None or ver.status is not VersionStatus.REGISTERING:
                return
            checks = list(ver.extra.get("pending_verification", []))
        for check in checks:
            digest = await _sha256_of(self._store, check["key"])
            if digest != check["sha256"]:
                return await self._fail_import(ver, f"checksum mismatch for {check['path']!r}")
        async with self._uow() as uow:
            current = await uow.versions.get_by_id(version_id)
            if current is None or current.status is not VersionStatus.REGISTERING:
                return
            extra = {k: v for k, v in current.extra.items() if k != "pending_verification"}
            await uow.versions.update(replace(current, status=VersionStatus.READY, extra=extra))
            await self._enqueue_registry_sync(uow, version_id)
            await uow.commit()

    async def sync_registry(self, version_id: str) -> None:
        """Job body: mirror a ready version into the external registry (no-op when disabled)."""
        async with self._uow() as uow:
            ver = await uow.versions.get_by_id(version_id)
            if ver is None or ver.status is not VersionStatus.READY or ver.registry_ref:
                return
            model = await uow.models.get(ver.model_id)
            assert model is not None
            assert ver.artifact_uri is not None
            info = RegistrationInfo(
                project_slug=await self._slug(uow, model),
                model_name=model.name,
                version=ver.version,
                artifact_uri=ver.artifact_uri,
                tags={
                    "neuronix_version_id": ver.id,
                    "neuronix_model_id": model.id,
                    "neuronix_digest": ver.artifact_digest or "",
                },
            )
        ref = await self._registry.on_version_registered(info)  # may raise: the job retries
        if ref is None:
            return
        async with self._uow() as uow:
            current = await uow.versions.get_by_id(version_id)
            if current is not None:
                await uow.versions.update(replace(current, registry_ref=ref))
                await uow.commit()

    # ----------------------------------------------------------------- helpers
    async def _load_model(
        self, uow: ModelsUnitOfWork, actor: Principal, model_id: str, action: Action
    ) -> Model:
        model = await uow.models.get(model_id)
        if model is None:
            raise NotFoundError("model not found")
        self._authz.require(actor, action, model.project_id)
        return model

    async def _require_registering(
        self, uow: ModelsUnitOfWork, model: Model, version: str
    ) -> ModelVersion:
        ver = await uow.versions.get(model.id, version)
        if ver is None:
            raise NotFoundError("version not found")
        if ver.status is not VersionStatus.REGISTERING:
            raise ConflictError(f"version is {ver.status.value}; artifacts are immutable")
        return ver

    @staticmethod
    async def _slug(uow: ModelsUnitOfWork, model: Model) -> str:
        project = await uow.projects.get(model.project_id)
        assert project is not None
        return project.slug

    async def _abort_files(self, session: UploadSession) -> None:
        for f in session.files:
            if f.mode == "multipart" and f.upload_id:
                await self._store.abort_multipart(f.key, f.upload_id)

    async def _enqueue_registry_sync(self, uow: ModelsUnitOfWork, version_id: str) -> None:
        if self._cfg.registry_sync:
            await uow.jobs.enqueue(
                JOB_REGISTRY_SYNC,
                {"version_id": version_id},
                now=self._clock.now(),
                max_attempts=self._cfg.job_max_attempts,
            )

    async def _fail_version(
        self,
        uow: ModelsUnitOfWork,
        ver: ModelVersion,
        session: UploadSession | None,
        reason: str,
    ) -> None:
        await uow.versions.update(
            replace(ver, status=VersionStatus.FAILED, extra={**ver.extra, "error": reason})
        )
        if session is not None:
            await uow.uploads.update(replace(session, status=UploadStatus.FAILED))

    async def _fail_import(self, ver: ModelVersion, reason: str) -> None:
        async with self._uow() as uow:
            current = await uow.versions.get_by_id(ver.id)
            if current is not None and current.status is VersionStatus.REGISTERING:
                await self._fail_version(uow, current, None, reason)
                await uow.commit()


async def _sha256_of(store: ArtifactStore, key: str) -> str:
    digest = hashlib.sha256()
    async for chunk in store.read_stream(key):
        digest.update(chunk)
    return digest.hexdigest()
