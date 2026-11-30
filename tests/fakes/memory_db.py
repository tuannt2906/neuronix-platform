"""In-memory repositories and unit of work for service-level unit tests.

Changes apply immediately (commit is a no-op), which is enough to test business rules; transaction
semantics are covered by the integration tests against PostgreSQL.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime
from types import TracebackType
from typing import Any, Self

from neuronix.deployment.domain import (
    ClusterRecord,
    Deployment,
    DeploymentEvent,
    DeploymentState,
    EndpointRecord,
)
from neuronix.models.domain import (
    Approval,
    Model,
    ModelVersion,
    UploadSession,
    UploadStatus,
)
from neuronix.router.aliases import Alias
from neuronix.security.domain import (
    ApiKeyRecord,
    AuditEntry,
    AuditRecord,
    Binding,
    PrincipalRecord,
    ProjectRecord,
    Role,
)
from tests.fakes import memory_serving


@dataclass
class MemoryDb:
    projects: dict[str, ProjectRecord] = field(default_factory=dict)
    principals: dict[str, PrincipalRecord] = field(default_factory=dict)
    bindings: list[tuple[str, str | None, Role]] = field(default_factory=list)
    keys: dict[str, ApiKeyRecord] = field(default_factory=dict)
    audit: list[AuditRecord] = field(default_factory=list)
    models: dict[str, Model] = field(default_factory=dict)
    versions: dict[str, ModelVersion] = field(default_factory=dict)
    uploads: dict[str, UploadSession] = field(default_factory=dict)
    jobs: list[dict[str, Any]] = field(default_factory=list)
    versions_in_use: set[str] = field(default_factory=set)
    approvals: dict[tuple[str, str], Approval] = field(default_factory=dict)
    deployments: dict[str, Deployment] = field(default_factory=dict)
    events: list[DeploymentEvent] = field(default_factory=list)
    endpoints: dict[str, dict[str, EndpointRecord]] = field(default_factory=dict)
    clusters: dict[str, ClusterRecord] = field(default_factory=dict)
    aliases: dict[str, Alias] = field(default_factory=dict)
    usage: list[dict[str, Any]] = field(default_factory=list)

    def uow(self) -> "MemoryUow":
        return MemoryUow(self)

    def actions(self) -> list[str]:
        return [r.entry.action for r in self.audit]


class _Projects:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def add(self, project: ProjectRecord) -> None:
        self.db.projects[project.id] = project

    async def get(self, project_id: str) -> ProjectRecord | None:
        return self.db.projects.get(project_id)

    async def get_by_slug(self, slug: str) -> ProjectRecord | None:
        return next((p for p in self.db.projects.values() if p.slug == slug), None)

    async def list_all(self) -> list[ProjectRecord]:
        return sorted(self.db.projects.values(), key=lambda p: p.slug)


class _Principals:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def add(self, principal: PrincipalRecord) -> None:
        self.db.principals[principal.id] = principal

    async def get(self, principal_id: str) -> PrincipalRecord | None:
        return self.db.principals.get(principal_id)


class _Bindings:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def add(self, principal_id: str, project_id: str | None, role: Role) -> None:
        self.db.bindings.append((principal_id, project_id, role))

    async def for_principal(self, principal_id: str) -> list[Binding]:
        return [Binding(p, r) for pid, p, r in self.db.bindings if pid == principal_id]


class _Keys:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def add(self, key: ApiKeyRecord) -> None:
        self.db.keys[key.id] = key

    async def get(self, key_id: str) -> ApiKeyRecord | None:
        return self.db.keys.get(key_id)

    async def get_by_prefix(self, prefix: str) -> ApiKeyRecord | None:
        return next((k for k in self.db.keys.values() if k.prefix == prefix), None)

    async def list_for_project(self, project_id: str) -> list[ApiKeyRecord]:
        return [k for k in self.db.keys.values() if k.project_id == project_id]

    async def revoke(self, key_id: str, now: datetime) -> bool:
        key = self.db.keys.get(key_id)
        if key is None or key.revoked_at is not None:
            return False
        self.db.keys[key_id] = replace(key, revoked_at=now)
        return True

    async def set_expiry(self, key_id: str, expires_at: datetime) -> None:
        self.db.keys[key_id] = replace(self.db.keys[key_id], expires_at=expires_at)

    async def touch(self, key_id: str, now: datetime) -> None:
        self.db.keys[key_id] = replace(self.db.keys[key_id], last_used_at=now)


class _Audit:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def add(self, entry: AuditEntry, *, ts: datetime) -> None:
        self.db.audit.append(AuditRecord(id=len(self.db.audit) + 1, ts=ts, entry=entry))

    async def list(
        self,
        *,
        limit: int,
        before_id: int | None = None,
        action: str | None = None,
        project_id: str | None = None,
    ) -> list[AuditRecord]:
        rows = [
            r
            for r in reversed(self.db.audit)
            if (before_id is None or r.id < before_id)
            and (action is None or r.entry.action == action)
            and (project_id is None or r.entry.project_id == project_id)
        ]
        return rows[:limit]


class _Models:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def add(self, model: Model) -> None:
        self.db.models[model.id] = model

    async def get(self, model_id: str) -> Model | None:
        return self.db.models.get(model_id)

    async def get_active_by_name(self, project_id: str, name: str) -> Model | None:
        return next(
            (
                m
                for m in self.db.models.values()
                if m.project_id == project_id and m.name == name and m.archived_at is None
            ),
            None,
        )

    async def list(
        self,
        *,
        project_id: str | None,
        task: str | None,
        name: str | None,
        include_archived: bool,
        limit: int,
        after_id: str | None,
    ) -> list[Model]:
        rows = sorted(self.db.models.values(), key=lambda m: m.id)
        rows = [
            m
            for m in rows
            if (project_id is None or m.project_id == project_id)
            and (task is None or m.task.value == task)
            and (name is None or m.name == name)
            and (include_archived or m.archived_at is None)
            and (after_id is None or m.id > after_id)
        ]
        return rows[:limit]

    async def archive(self, model_id: str, now: datetime) -> None:
        self.db.models[model_id] = replace(self.db.models[model_id], archived_at=now)


class _Versions:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def add(self, version: ModelVersion) -> None:
        self.db.versions[version.id] = version

    async def get(self, model_id: str, version: str) -> ModelVersion | None:
        return next(
            (
                v
                for v in self.db.versions.values()
                if v.model_id == model_id and v.version == version
            ),
            None,
        )

    async def get_by_id(self, version_id: str) -> ModelVersion | None:
        return self.db.versions.get(version_id)

    async def list_for_model(self, model_id: str) -> list[ModelVersion]:
        return sorted(
            (v for v in self.db.versions.values() if v.model_id == model_id), key=lambda v: v.id
        )

    async def update(self, version: ModelVersion) -> None:
        self.db.versions[version.id] = version

    async def get_approval(self, version_id: str, environment: str) -> Approval | None:
        return self.db.approvals.get((version_id, environment))

    async def set_approval(self, approval: Approval) -> None:
        self.db.approvals[(approval.version_id, approval.environment)] = approval

    async def list_approvals(self, version_id: str) -> list[Approval]:
        return sorted(
            (a for (v, _), a in self.db.approvals.items() if v == version_id),
            key=lambda a: a.environment,
        )

    async def in_use(self, version_ids: list[str]) -> list[str]:
        live = {
            d.model_version_id
            for d in self.db.deployments.values()
            if d.state is not DeploymentState.TERMINATED
        }
        return [v for v in version_ids if v in self.db.versions_in_use or v in live]


class _Uploads:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def add(self, session: UploadSession) -> None:
        self.db.uploads[session.id] = session

    async def get(self, upload_id: str) -> UploadSession | None:
        return self.db.uploads.get(upload_id)

    async def update(self, session: UploadSession) -> None:
        self.db.uploads[session.id] = session

    async def list_open_for_version(self, version_id: str) -> list[UploadSession]:
        return [
            s
            for s in self.db.uploads.values()
            if s.version_id == version_id and s.status is UploadStatus.OPEN
        ]


class _Jobs:
    def __init__(self, db: MemoryDb) -> None:
        self.db = db

    async def enqueue(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        now: datetime,
        max_attempts: int,
        run_after: datetime | None = None,
    ) -> object:
        self.db.jobs.append({"kind": kind, "payload": payload})
        return None


class MemoryUow:
    def __init__(self, db: MemoryDb) -> None:
        self.projects = _Projects(db)
        self.principals = _Principals(db)
        self.role_bindings = _Bindings(db)
        self.api_keys = _Keys(db)
        self.audit = _Audit(db)
        self.models = _Models(db)
        self.versions = _Versions(db)
        self.uploads = _Uploads(db)
        self.jobs = _Jobs(db)
        self.deployments = memory_serving.Deployments(db)
        self.clusters = memory_serving.Clusters(db)
        self.aliases = memory_serving.Aliases(db)
        self.usage = memory_serving.Usage(db)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        return None
