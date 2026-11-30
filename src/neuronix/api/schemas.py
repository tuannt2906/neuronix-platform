"""Request and response schemas of the management API (the OpenAPI contract)."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from neuronix.models.domain import Approval, Model, ModelVersion, Task
from neuronix.models.service import UploadInit
from neuronix.security.domain import ApiKeyRecord, AuditRecord, Principal, Role


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ModelCreate(BaseModel):
    name: str
    task: Task
    architecture: str | None = None
    framework: str | None = None
    description: str | None = None
    project_id: str | None = None


class ModelOut(_Out):
    id: str
    project_id: str
    name: str
    task: Task
    architecture: str | None
    framework: str | None
    description: str | None
    created_at: datetime
    archived_at: datetime | None

    @classmethod
    def of(cls, m: Model) -> "ModelOut":
        return cls.model_validate(m)


class VersionCreate(BaseModel):
    version: str
    format: str | None = None
    quantization: str | None = None
    context_length: int | None = Field(default=None, ge=1)
    required_gpu_memory_gib: float | None = Field(default=None, gt=0)
    supported_engines: list[str] = Field(default_factory=list)
    base_version_id: str | None = None
    adapter_type: Literal["lora"] | None = None
    license: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
    source: Literal["upload", "hub"] = "upload"


class ApprovalIn(BaseModel):
    environment: str
    decision: Literal["approved", "rejected"] = "approved"


class ApprovalOut(_Out):
    version_id: str
    environment: str
    status: str
    decided_by: str | None
    decided_at: datetime

    @classmethod
    def of(cls, a: Approval) -> "ApprovalOut":
        return cls(
            version_id=a.version_id,
            environment=a.environment,
            status=a.status.value,
            decided_by=a.decided_by,
            decided_at=a.decided_at,
        )


class VersionOut(_Out):
    id: str
    model_id: str
    version: str
    status: str
    source: str
    source_ref: str | None
    artifact_uri: str | None
    artifact_digest: str | None
    size_bytes: int | None
    format: str | None
    quantization: str | None
    context_length: int | None
    required_gpu_memory_gib: float | None
    supported_engines: list[str]
    base_version_id: str | None
    adapter_type: str | None
    license: str | None
    registry_ref: dict[str, Any] | None
    extra: dict[str, Any]
    created_at: datetime

    @classmethod
    def of(cls, v: ModelVersion) -> "VersionOut":
        return cls(
            **{
                k: getattr(v, k)
                for k in cls.model_fields
                if k not in ("status", "source", "supported_engines")
            },
            status=v.status.value,
            source=v.source.value,
            supported_engines=list(v.supported_engines),
        )


class ModelDetailOut(BaseModel):
    model: ModelOut
    versions: list[VersionOut]


class FileIn(BaseModel):
    path: str
    size: int = Field(ge=0)
    sha256: str | None = None


class UploadInitIn(BaseModel):
    files: list[FileIn] = Field(min_length=1)


class PartOut(BaseModel):
    part_number: int
    url: str


class FileUploadOut(BaseModel):
    path: str
    mode: Literal["single", "multipart"]
    part_size: int
    upload_url: str | None = None  # mode == "single": PUT the whole file here
    parts: list[PartOut] = Field(default_factory=list)  # mode == "multipart"


class UploadInitOut(BaseModel):
    upload_id: str
    expires_at: datetime
    files: list[FileUploadOut]

    @classmethod
    def of(cls, init: UploadInit) -> "UploadInitOut":
        return cls(
            upload_id=init.session.id,
            expires_at=init.session.expires_at,
            files=[
                FileUploadOut(
                    path=f.path,
                    mode=f.mode,  # type: ignore[arg-type]
                    part_size=f.part_size,
                    upload_url=f.single_url,
                    parts=[PartOut(part_number=n, url=u) for n, u in f.parts],
                )
                for f in init.files
            ],
        )


class PartIn(BaseModel):
    part_number: int = Field(ge=1)
    etag: str


class FileCompleteIn(BaseModel):
    path: str
    parts: list[PartIn]


class UploadCompleteIn(BaseModel):
    files: list[FileCompleteIn] = Field(default_factory=list)  # multipart files only


class ImportIn(BaseModel):
    repo_id: str
    revision: str = "main"
    include: list[str] = Field(default_factory=list)


class ImportOut(BaseModel):
    version_id: str
    status: str = "importing"


class ApiKeyCreate(BaseModel):
    name: str | None = None
    project_id: str | None = None
    scopes: list[Literal["management", "inference"]] | None = None
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    service_account: str | None = None
    role: Role = Role.INFERENCE
    # per-key limits over the gateway defaults: requests per minute, tokens per minute and
    # simultaneous requests
    quota: dict[Literal["rpm", "tpm", "concurrency"], int] | None = None


class ApiKeyRotate(BaseModel):
    grace_hours: int = Field(default=24, ge=0, le=24 * 90)


class ApiKeyOut(BaseModel):
    id: str
    prefix: str
    name: str | None
    project_id: str
    principal_id: str
    scopes: list[str]
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    quota: dict[str, int] | None = None

    @classmethod
    def of(cls, k: ApiKeyRecord) -> "ApiKeyOut":
        return cls(
            id=k.id,
            prefix=k.prefix,
            name=k.name,
            project_id=k.project_id,
            principal_id=k.principal_id,
            scopes=sorted(k.scopes),
            expires_at=k.expires_at,
            revoked_at=k.revoked_at,
            last_used_at=k.last_used_at,
            quota=k.rate_limit_override,
        )


class ApiKeyCreated(ApiKeyOut):
    key: str = Field(description="The secret. Shown once and never retrievable again.")


class AuditOut(BaseModel):
    id: int
    ts: datetime
    action: str
    actor_id: str | None
    resource_type: str | None
    resource_id: str | None
    project_id: str | None
    request_id: str | None
    details: dict[str, Any]

    @classmethod
    def of(cls, r: AuditRecord) -> "AuditOut":
        e = r.entry
        return cls(
            id=r.id,
            ts=r.ts,
            action=e.action,
            actor_id=e.actor_id,
            resource_type=e.resource_type,
            resource_id=e.resource_id,
            project_id=e.project_id,
            request_id=e.request_id,
            details=e.details,
        )


class MeOut(BaseModel):
    id: str
    name: str
    kind: str
    project_id: str
    roles: list[str]
    scopes: list[str]

    @classmethod
    def of(cls, p: Principal) -> "MeOut":
        return cls(
            id=p.id,
            name=p.name,
            kind=p.kind,
            project_id=p.project_id,
            roles=sorted({b.role.value for b in p.bindings}),
            scopes=sorted(p.scopes),
        )
