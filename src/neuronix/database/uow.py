"""Unit of Work: one transaction, with every repository bound to its session."""

from types import TracebackType
from typing import Self

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from neuronix.database.repositories.catalog import (
    SqlModelRepository,
    SqlUploadRepository,
    SqlVersionRepository,
)
from neuronix.database.repositories.jobs import SqlJobRepository
from neuronix.database.repositories.routing import SqlAliasRepository, SqlUsageRepository
from neuronix.database.repositories.security import (
    SqlApiKeyRepository,
    SqlAuditRepository,
    SqlPrincipalRepository,
    SqlProjectRepository,
    SqlRoleBindingRepository,
)
from neuronix.database.repositories.serving import SqlClusterRepository, SqlDeploymentRepository


class SqlUnitOfWork:
    """Structurally satisfies the per-module unit-of-work ports. Rolls back unless committed."""

    jobs: SqlJobRepository
    projects: SqlProjectRepository
    principals: SqlPrincipalRepository
    role_bindings: SqlRoleBindingRepository
    api_keys: SqlApiKeyRepository
    audit: SqlAuditRepository
    models: SqlModelRepository
    versions: SqlVersionRepository
    uploads: SqlUploadRepository
    deployments: SqlDeploymentRepository
    clusters: SqlClusterRepository
    aliases: SqlAliasRepository
    usage: SqlUsageRepository

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> Self:
        s = self._session = self._session_factory()
        self.jobs = SqlJobRepository(s)
        self.projects = SqlProjectRepository(s)
        self.principals = SqlPrincipalRepository(s)
        self.role_bindings = SqlRoleBindingRepository(s)
        self.api_keys = SqlApiKeyRepository(s)
        self.audit = SqlAuditRepository(s)
        self.models = SqlModelRepository(s)
        self.versions = SqlVersionRepository(s)
        self.uploads = SqlUploadRepository(s)
        self.deployments = SqlDeploymentRepository(s)
        self.clusters = SqlClusterRepository(s)
        self.aliases = SqlAliasRepository(s)
        self.usage = SqlUsageRepository(s)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._session is not None
        try:
            await self._session.rollback()  # no-op after commit; discards uncommitted work
        finally:
            await self._session.close()
            self._session = None

    async def commit(self) -> None:
        assert self._session is not None
        await self._session.commit()
