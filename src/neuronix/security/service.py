"""Authentication, authorization and audit use cases."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from neuronix.core.clock import Clock
from neuronix.core.context import current_request_id
from neuronix.core.errors import (
    AuthenticationError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from neuronix.core.ids import PREFIX_API_KEY, PREFIX_PRINCIPAL, PREFIX_PROJECT, new_id
from neuronix.security.api_keys import (
    extract_bearer,
    generate_api_key,
    hash_key,
    parse_api_key,
    verify_key,
)
from neuronix.security.domain import (
    ALL_SCOPES,
    ROLE_ACTIONS,
    Action,
    ApiKeyRecord,
    AuditEntry,
    AuditRecord,
    Principal,
    PrincipalRecord,
    ProjectRecord,
    Role,
    is_allowed,
)
from neuronix.security.ports import AuditSink, SecurityUnitOfWork

_DUMMY_HMAC = hash_key("dummy-pepper", "dummy")


class Authorizer:
    def can(self, principal: Principal, action: Action, project_id: str | None) -> bool:
        return is_allowed(principal, action, project_id)

    def require(self, principal: Principal, action: Action, project_id: str | None) -> None:
        if not is_allowed(principal, action, project_id):
            raise PermissionDeniedError(details={"action": action.value})


@dataclass(frozen=True, slots=True)
class CreatedKey:
    record: ApiKeyRecord
    full_key: str  # returned once, never retrievable again


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    project: ProjectRecord
    principal: PrincipalRecord
    key: CreatedKey


async def write_audit(
    uow: AuditSink,
    clock: Clock,
    actor: Principal | None,
    action: str,
    *,
    resource_type: str | None = None,
    resource_id: str | None = None,
    project_id: str | None = None,
    details: dict[str, object] | None = None,
) -> None:
    """Audit entries are written in the same transaction as the change they describe."""
    await uow.audit.add(
        AuditEntry(
            action=action,
            actor_id=actor.id if actor else None,
            resource_type=resource_type,
            resource_id=resource_id,
            project_id=project_id,
            request_id=current_request_id(),
            details=dict(details or {}),
        ),
        ts=clock.now(),
    )


class AuthService:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], SecurityUnitOfWork],
        pepper: str,
        env: str,
        clock: Clock,
        authorizer: Authorizer | None = None,
        last_used_update_seconds: int = 60,
    ) -> None:
        if len(pepper) < 16:
            raise InvalidRequestError("api key pepper must be at least 16 characters")
        self._uow = uow_factory
        self._pepper = pepper
        self._env = env
        self._clock = clock
        self._authz = authorizer or Authorizer()
        self._touch_seconds = last_used_update_seconds

    async def authenticate(self, authorization: str | None) -> Principal:
        raw = extract_bearer(authorization)
        parsed = parse_api_key(raw)
        async with self._uow() as uow:
            key = await uow.api_keys.get_by_prefix(parsed.prefix)
            stored = key.key_hmac if key else _DUMMY_HMAC  # uniform work for unknown prefixes
            valid = verify_key(self._pepper, raw, stored)
            now = self._clock.now()
            if key is None or not valid or not key.is_usable(now):
                raise AuthenticationError()
            record = await uow.principals.get(key.principal_id)
            if record is None or record.disabled:
                raise AuthenticationError()
            bindings = await uow.role_bindings.for_principal(record.id)
            if (
                key.last_used_at is None
                or (now - key.last_used_at).total_seconds() >= self._touch_seconds
            ):
                await uow.api_keys.touch(key.id, now)
                await uow.commit()
        return Principal(
            id=record.id,
            name=record.name,
            kind=record.kind,
            project_id=key.project_id,
            bindings=frozenset(bindings),
            scopes=key.scopes,
            key_id=key.id,
            rate_limit_rpm=(key.rate_limit_override or {}).get("rpm"),
        )

    async def create_api_key(
        self,
        actor: Principal,
        *,
        project_id: str,
        name: str | None = None,
        scopes: frozenset[str] | None = None,
        expires_in_days: int | None = None,
        service_account: str | None = None,
        role: Role = Role.INFERENCE,
    ) -> CreatedKey:
        """Create a key for ``actor`` or, with ``service_account``, for a new service principal."""
        self._authz.require(actor, Action.KEY_MANAGE, project_id)
        wanted = scopes if scopes is not None else ALL_SCOPES
        if not wanted or not wanted <= ALL_SCOPES:
            raise InvalidRequestError("scopes must be a non-empty subset of management, inference")
        if role is Role.PLATFORM_ADMIN:
            raise InvalidRequestError("platform-admin cannot be granted through a project key")
        held = frozenset().union(
            *(ROLE_ACTIONS[b.role] for b in actor.bindings if b.project_id in (None, project_id))
        )
        if not ROLE_ACTIONS[role] <= held:  # delegation never escalates privileges
            raise PermissionDeniedError("cannot grant a role with permissions you do not hold")
        now = self._clock.now()
        async with self._uow() as uow:
            if await uow.projects.get(project_id) is None:
                raise NotFoundError("project not found")
            principal_id = actor.id
            if service_account:
                principal_id = new_id(PREFIX_PRINCIPAL)
                await uow.principals.add(
                    PrincipalRecord(id=principal_id, kind="service", name=service_account)
                )
                await uow.role_bindings.add(principal_id, project_id, role)
            generated = generate_api_key(self._env, self._pepper)
            record = ApiKeyRecord(
                id=new_id(PREFIX_API_KEY),
                prefix=generated.prefix,
                key_hmac=generated.key_hmac,
                principal_id=principal_id,
                project_id=project_id,
                name=name,
                scopes=wanted,
                expires_at=now + timedelta(days=expires_in_days) if expires_in_days else None,
            )
            await uow.api_keys.add(record)
            await write_audit(
                uow,
                self._clock,
                actor,
                "api_key.create",
                resource_type="api_key",
                resource_id=record.id,
                project_id=project_id,
                details={"prefix": record.prefix, "service_account": service_account},
            )
            await uow.commit()
        return CreatedKey(record=record, full_key=generated.full_key)

    async def list_api_keys(self, actor: Principal, project_id: str) -> list[ApiKeyRecord]:
        self._authz.require(actor, Action.KEY_MANAGE, project_id)
        async with self._uow() as uow:
            return await uow.api_keys.list_for_project(project_id)

    async def revoke_api_key(self, actor: Principal, key_id: str) -> None:
        async with self._uow() as uow:
            key = await uow.api_keys.get(key_id)
            if key is None:
                raise NotFoundError("api key not found")
            self._authz.require(actor, Action.KEY_MANAGE, key.project_id)
            await uow.api_keys.revoke(key_id, self._clock.now())
            await write_audit(
                uow,
                self._clock,
                actor,
                "api_key.revoke",
                resource_type="api_key",
                resource_id=key_id,
                project_id=key.project_id,
            )
            await uow.commit()

    async def list_audit(
        self,
        actor: Principal,
        *,
        limit: int = 50,
        before_id: int | None = None,
        action: str | None = None,
        project_id: str | None = None,
    ) -> list[AuditRecord]:
        self._authz.require(actor, Action.AUDIT_READ, None)
        async with self._uow() as uow:
            return await uow.audit.list(
                limit=limit, before_id=before_id, action=action, project_id=project_id
            )

    async def bootstrap_admin(
        self, *, project_slug: str, project_name: str, admin_name: str
    ) -> BootstrapResult:
        """Create (or reuse) a project and a platform-admin principal with a fresh key.

        Used once per environment by ``neuronix bootstrap-admin``; there is no actor yet.
        """
        if not project_slug or not admin_name:
            raise InvalidRequestError("project slug and admin name are required")
        now = self._clock.now()
        async with self._uow() as uow:
            project = await uow.projects.get_by_slug(project_slug)
            if project is None:
                project = ProjectRecord(
                    id=new_id(PREFIX_PROJECT), slug=project_slug, name=project_name
                )
                await uow.projects.add(project)
            principal = PrincipalRecord(id=new_id(PREFIX_PRINCIPAL), kind="user", name=admin_name)
            await uow.principals.add(principal)
            await uow.role_bindings.add(principal.id, None, Role.PLATFORM_ADMIN)
            generated = generate_api_key(self._env, self._pepper)
            record = ApiKeyRecord(
                id=new_id(PREFIX_API_KEY),
                prefix=generated.prefix,
                key_hmac=generated.key_hmac,
                principal_id=principal.id,
                project_id=project.id,
                name="bootstrap",
            )
            await uow.api_keys.add(record)
            await write_audit(
                uow,
                self._clock,
                None,
                "bootstrap.admin",
                resource_type="principal",
                resource_id=principal.id,
                project_id=project.id,
                details={"created_at": now.isoformat()},
            )
            await uow.commit()
        return BootstrapResult(project, principal, CreatedKey(record, generated.full_key))
