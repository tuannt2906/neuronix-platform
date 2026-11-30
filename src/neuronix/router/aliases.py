"""Model aliases: stable public names that route to one or more deployments (canary, failover)."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Protocol, Self

from neuronix.core.clock import Clock
from neuronix.core.errors import ConflictError, InvalidRequestError, NotFoundError
from neuronix.core.ids import new_id
from neuronix.router.domain import POLICIES
from neuronix.security.domain import Action, Principal
from neuronix.security.ports import AuditRepository
from neuronix.security.service import Authorizer, write_audit

_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


@dataclass(frozen=True, slots=True)
class AliasTarget:
    deployment_id: str
    weight: int = 1
    priority: int = 0


@dataclass(frozen=True, slots=True)
class Alias:
    id: str
    project_id: str
    name: str
    routing_policy: str
    targets: tuple[AliasTarget, ...]


class AliasRepository(Protocol):
    async def add(self, alias: Alias) -> None: ...
    async def get(self, alias_id: str) -> Alias | None: ...
    async def get_by_name(self, project_id: str, name: str) -> Alias | None: ...
    async def list_for_project(self, project_id: str | None) -> list[Alias]: ...
    async def replace(self, alias: Alias) -> None: ...
    async def delete(self, alias_id: str) -> None: ...
    async def deployment_project(self, deployment_id: str) -> str | None: ...


class AliasUnitOfWork(Protocol):
    @property
    def aliases(self) -> AliasRepository: ...
    @property
    def audit(self) -> AuditRepository: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...
    async def commit(self) -> None: ...


class AliasService:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], AliasUnitOfWork],
        clock: Clock,
        authorizer: Authorizer | None = None,
    ) -> None:
        self._uow = uow_factory
        self._clock = clock
        self._authz = authorizer or Authorizer()

    def _check(self, name: str, policy: str, targets: list[AliasTarget]) -> None:
        if not _NAME.match(name):
            raise InvalidRequestError(
                "alias name must be lowercase letters, digits, '.', '_' or '-' (max 63 chars)"
            )
        if policy not in POLICIES:
            raise InvalidRequestError(f"routing_policy must be one of {', '.join(POLICIES)}")
        if not targets:
            raise InvalidRequestError("an alias needs at least one target deployment")
        if len({t.deployment_id for t in targets}) != len(targets):
            raise InvalidRequestError("duplicate target deployments")
        if any(t.weight < 0 or t.priority < 0 for t in targets):
            raise InvalidRequestError("weight and priority must not be negative")
        if policy == "weighted" and not any(t.weight > 0 for t in targets):
            raise InvalidRequestError("a weighted alias needs at least one positive weight")

    async def create(
        self, actor: Principal, *, name: str, routing_policy: str, targets: list[AliasTarget]
    ) -> Alias:
        self._authz.require(actor, Action.DEPLOYMENT_WRITE, actor.project_id)
        self._check(name, routing_policy, targets)
        async with self._uow() as uow:
            await self._targets_belong(uow, actor.project_id, targets)
            if await uow.aliases.get_by_name(actor.project_id, name) is not None:
                raise ConflictError(f"alias {name!r} already exists")
            alias = Alias(new_id("als"), actor.project_id, name, routing_policy, tuple(targets))
            await uow.aliases.add(alias)
            await write_audit(
                uow,
                self._clock,
                actor,
                "alias.create",
                resource_type="alias",
                resource_id=alias.id,
                project_id=alias.project_id,
                details={"name": name, "policy": routing_policy, "targets": len(targets)},
            )
            await uow.commit()
        return alias

    async def update(
        self,
        actor: Principal,
        alias_id: str,
        *,
        routing_policy: str | None = None,
        targets: list[AliasTarget] | None = None,
    ) -> Alias:
        async with self._uow() as uow:
            alias = await self._load(uow, actor, alias_id)
            policy = routing_policy or alias.routing_policy
            new_targets = targets if targets is not None else list(alias.targets)
            self._check(alias.name, policy, new_targets)
            await self._targets_belong(uow, alias.project_id, new_targets)
            updated = Alias(alias.id, alias.project_id, alias.name, policy, tuple(new_targets))
            await uow.aliases.replace(updated)
            await write_audit(
                uow,
                self._clock,
                actor,
                "alias.update",
                resource_type="alias",
                resource_id=alias.id,
                project_id=alias.project_id,
                details={"policy": policy, "targets": len(new_targets)},
            )
            await uow.commit()
        return updated

    async def delete(self, actor: Principal, alias_id: str) -> None:
        async with self._uow() as uow:
            alias = await self._load(uow, actor, alias_id)
            await uow.aliases.delete(alias_id)
            await write_audit(
                uow,
                self._clock,
                actor,
                "alias.delete",
                resource_type="alias",
                resource_id=alias_id,
                project_id=alias.project_id,
            )
            await uow.commit()

    async def get(self, actor: Principal, alias_id: str) -> Alias:
        async with self._uow() as uow:
            alias = await uow.aliases.get(alias_id)
            if alias is None:
                raise NotFoundError("alias not found")
            self._authz.require(actor, Action.DEPLOYMENT_READ, alias.project_id)
            return alias

    async def list_aliases(self, actor: Principal) -> list[Alias]:
        self._authz.require(actor, Action.DEPLOYMENT_READ, actor.project_id)
        async with self._uow() as uow:
            return await uow.aliases.list_for_project(
                None if actor.is_platform_admin else actor.project_id
            )

    async def _load(self, uow: AliasUnitOfWork, actor: Principal, alias_id: str) -> Alias:
        alias = await uow.aliases.get(alias_id)
        if alias is None:
            raise NotFoundError("alias not found")
        self._authz.require(actor, Action.DEPLOYMENT_WRITE, alias.project_id)
        return alias

    async def _targets_belong(
        self, uow: AliasUnitOfWork, project_id: str, targets: list[AliasTarget]
    ) -> None:
        for t in targets:
            if await uow.aliases.deployment_project(t.deployment_id) != project_id:
                raise InvalidRequestError(
                    f"deployment {t.deployment_id!r} not found in this project"
                )
