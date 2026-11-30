"""SQL implementations of the security module's repository ports."""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from neuronix.database.orm import (
    ApiKeyRow,
    AuditLogRow,
    PrincipalRow,
    ProjectRow,
    RoleBindingRow,
)
from neuronix.security.domain import (
    ApiKeyRecord,
    AuditEntry,
    AuditRecord,
    Binding,
    PrincipalRecord,
    ProjectRecord,
    Role,
)


class SqlProjectRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, project: ProjectRecord) -> None:
        self._s.add(
            ProjectRow(
                id=project.id,
                slug=project.slug,
                name=project.name,
                quota_policy=project.quota_policy,
            )
        )
        await self._s.flush()

    async def get(self, project_id: str) -> ProjectRecord | None:
        return _project(await self._s.get(ProjectRow, project_id))

    async def get_by_slug(self, slug: str) -> ProjectRecord | None:
        row = (await self._s.execute(select(ProjectRow).where(ProjectRow.slug == slug))).scalar()
        return _project(row)

    async def list_all(self) -> list[ProjectRecord]:
        rows = (await self._s.execute(select(ProjectRow).order_by(ProjectRow.slug))).scalars()
        return [p for r in rows if (p := _project(r)) is not None]


def _project(row: ProjectRow | None) -> ProjectRecord | None:
    if row is None:
        return None
    return ProjectRecord(
        id=row.id, slug=row.slug, name=row.name, quota_policy=dict(row.quota_policy)
    )


class SqlPrincipalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, principal: PrincipalRecord) -> None:
        self._s.add(
            PrincipalRow(
                id=principal.id,
                kind=principal.kind,
                name=principal.name,
                email=principal.email,
                disabled=principal.disabled,
            )
        )
        await self._s.flush()

    async def get(self, principal_id: str) -> PrincipalRecord | None:
        row = await self._s.get(PrincipalRow, principal_id)
        if row is None:
            return None
        return PrincipalRecord(
            id=row.id, kind=row.kind, name=row.name, email=row.email, disabled=row.disabled
        )


class SqlRoleBindingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, principal_id: str, project_id: str | None, role: Role) -> None:
        self._s.add(
            RoleBindingRow(principal_id=principal_id, project_id=project_id, role=role.value)
        )
        await self._s.flush()

    async def for_principal(self, principal_id: str) -> list[Binding]:
        rows = (
            await self._s.execute(
                select(RoleBindingRow).where(RoleBindingRow.principal_id == principal_id)
            )
        ).scalars()
        return [Binding(project_id=r.project_id, role=Role(r.role)) for r in rows]


class SqlApiKeyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, key: ApiKeyRecord) -> None:
        self._s.add(
            ApiKeyRow(
                id=key.id,
                prefix=key.prefix,
                name=key.name,
                key_hmac=key.key_hmac,
                principal_id=key.principal_id,
                project_id=key.project_id,
                scopes=sorted(key.scopes),
                expires_at=key.expires_at,
                rate_limit_override=key.rate_limit_override,
            )
        )
        await self._s.flush()

    async def get(self, key_id: str) -> ApiKeyRecord | None:
        return _key(await self._s.get(ApiKeyRow, key_id))

    async def get_by_prefix(self, prefix: str) -> ApiKeyRecord | None:
        row = (await self._s.execute(select(ApiKeyRow).where(ApiKeyRow.prefix == prefix))).scalar()
        return _key(row)

    async def list_for_project(self, project_id: str) -> list[ApiKeyRecord]:
        rows = (
            await self._s.execute(
                select(ApiKeyRow).where(ApiKeyRow.project_id == project_id).order_by(ApiKeyRow.id)
            )
        ).scalars()
        return [k for r in rows if (k := _key(r)) is not None]

    async def revoke(self, key_id: str, now: datetime) -> bool:
        result = await self._s.execute(
            update(ApiKeyRow)
            .where(ApiKeyRow.id == key_id, ApiKeyRow.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def set_expiry(self, key_id: str, expires_at: datetime) -> None:
        await self._s.execute(
            update(ApiKeyRow).where(ApiKeyRow.id == key_id).values(expires_at=expires_at)
        )

    async def touch(self, key_id: str, now: datetime) -> None:
        await self._s.execute(
            update(ApiKeyRow).where(ApiKeyRow.id == key_id).values(last_used_at=now)
        )


def _key(row: ApiKeyRow | None) -> ApiKeyRecord | None:
    if row is None:
        return None
    return ApiKeyRecord(
        id=row.id,
        prefix=row.prefix,
        key_hmac=bytes(row.key_hmac),
        principal_id=row.principal_id,
        project_id=row.project_id,
        name=row.name,
        scopes=frozenset(row.scopes),
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        last_used_at=row.last_used_at,
        rate_limit_override=row.rate_limit_override,
    )


class SqlAuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, entry: AuditEntry, *, ts: datetime) -> None:
        self._s.add(
            AuditLogRow(
                ts=ts,
                actor_id=entry.actor_id,
                action=entry.action,
                resource_type=entry.resource_type,
                resource_id=entry.resource_id,
                project_id=entry.project_id,
                request_id=entry.request_id,
                details=entry.details,
            )
        )
        await self._s.flush()

    async def list(
        self,
        *,
        limit: int,
        before_id: int | None = None,
        action: str | None = None,
        project_id: str | None = None,
    ) -> list[AuditRecord]:
        query = select(AuditLogRow).order_by(AuditLogRow.id.desc()).limit(limit)
        if before_id is not None:
            query = query.where(AuditLogRow.id < before_id)
        if action:
            query = query.where(AuditLogRow.action == action)
        if project_id:
            query = query.where(AuditLogRow.project_id == project_id)
        rows = (await self._s.execute(query)).scalars()
        return [
            AuditRecord(
                id=r.id,
                ts=r.ts,
                entry=AuditEntry(
                    action=r.action,
                    actor_id=r.actor_id,
                    resource_type=r.resource_type,
                    resource_id=r.resource_id,
                    project_id=r.project_id,
                    request_id=r.request_id,
                    details=dict(r.details),
                ),
            )
            for r in rows
        ]
