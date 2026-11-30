"""Pure security domain: roles, actions, the permission matrix, principals and records."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class Role(StrEnum):
    PLATFORM_ADMIN = "platform-admin"
    PROJECT_ADMIN = "project-admin"
    DEVELOPER = "developer"
    VIEWER = "viewer"
    INFERENCE = "inference"


class Action(StrEnum):
    MODEL_READ = "model:read"
    MODEL_WRITE = "model:write"
    MODEL_DELETE = "model:delete"
    DEPLOYMENT_READ = "deployment:read"
    DEPLOYMENT_WRITE = "deployment:write"
    CLUSTER_READ = "cluster:read"
    USAGE_READ = "usage:read"
    KEY_MANAGE = "key:manage"
    APPROVAL_WRITE = "approval:write"
    AUDIT_READ = "audit:read"
    INFERENCE_INVOKE = "inference:invoke"


_READ = frozenset(
    {
        Action.MODEL_READ,
        Action.DEPLOYMENT_READ,
        Action.CLUSTER_READ,
        Action.USAGE_READ,
    }
)
_DEVELOP = _READ | {Action.MODEL_WRITE, Action.DEPLOYMENT_WRITE, Action.INFERENCE_INVOKE}
_PROJECT_ADMIN = _DEVELOP | {Action.MODEL_DELETE, Action.KEY_MANAGE, Action.APPROVAL_WRITE}

ROLE_ACTIONS: dict[Role, frozenset[Action]] = {
    Role.VIEWER: _READ,
    Role.DEVELOPER: frozenset(_DEVELOP),
    Role.PROJECT_ADMIN: frozenset(_PROJECT_ADMIN),
    Role.PLATFORM_ADMIN: frozenset(Action),  # everything, across projects
    Role.INFERENCE: frozenset({Action.INFERENCE_INVOKE, Action.MODEL_READ}),
}

SCOPE_MANAGEMENT = "management"
SCOPE_INFERENCE = "inference"
ALL_SCOPES = frozenset({SCOPE_MANAGEMENT, SCOPE_INFERENCE})


@dataclass(frozen=True, slots=True)
class Binding:
    project_id: str | None  # None = platform-wide
    role: Role


@dataclass(frozen=True, slots=True)
class Principal:
    id: str
    name: str
    kind: str  # "user" | "service"
    project_id: str  # the project the credential belongs to
    bindings: frozenset[Binding]
    scopes: frozenset[str] = ALL_SCOPES
    key_id: str | None = None
    rate_limit_rpm: int | None = None  # per-key override of the gateway default
    tpm_limit: int | None = None  # tokens per minute (per key)
    concurrency_limit: int | None = None  # simultaneous in-flight requests (per key)

    @property
    def is_platform_admin(self) -> bool:
        return any(b.role is Role.PLATFORM_ADMIN and b.project_id is None for b in self.bindings)


def required_scope(action: Action) -> str:
    return SCOPE_INFERENCE if action is Action.INFERENCE_INVOKE else SCOPE_MANAGEMENT


def is_allowed(principal: Principal, action: Action, project_id: str | None) -> bool:
    """May ``principal`` perform ``action`` on a resource of ``project_id``?

    ``project_id`` None means a platform-level resource (audit log, project administration).
    """
    if required_scope(action) not in principal.scopes:
        return False
    for binding in principal.bindings:
        platform_wide = binding.project_id is None
        if project_id is None:
            applies = platform_wide
        else:
            applies = platform_wide or binding.project_id == project_id
        if applies and action in ROLE_ACTIONS[binding.role]:
            return True
    return False


@dataclass(frozen=True, slots=True)
class ProjectRecord:
    id: str
    slug: str
    name: str
    quota_policy: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PrincipalRecord:
    id: str
    kind: str
    name: str
    email: str | None = None
    disabled: bool = False


@dataclass(frozen=True, slots=True)
class ApiKeyRecord:
    id: str
    prefix: str
    key_hmac: bytes
    principal_id: str
    project_id: str
    name: str | None = None
    scopes: frozenset[str] = ALL_SCOPES
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None
    rate_limit_override: dict[str, Any] | None = None

    def is_usable(self, now: datetime) -> bool:
        if self.revoked_at is not None:
            return False
        return self.expires_at is None or self.expires_at > now


@dataclass(frozen=True, slots=True)
class AuditEntry:
    action: str  # e.g. "model.create"
    actor_id: str | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    project_id: str | None = None
    request_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)  # never secrets


@dataclass(frozen=True, slots=True)
class AuditRecord:
    id: int
    ts: datetime
    entry: AuditEntry
