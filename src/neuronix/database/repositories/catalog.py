"""SQL implementations of the models module's repository ports."""

from dataclasses import asdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from neuronix.database.orm import (
    DeploymentRow,
    ModelRow,
    ModelUploadRow,
    ModelVersionRow,
    VersionApprovalRow,
)
from neuronix.models.domain import (
    Approval,
    ApprovalStatus,
    Model,
    ModelVersion,
    Task,
    UploadFile,
    UploadSession,
    UploadStatus,
    VersionSource,
    VersionStatus,
)


def _model(row: ModelRow | None) -> Model | None:
    if row is None:
        return None
    return Model(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        task=Task(row.task),
        created_at=row.created_at,
        architecture=row.architecture,
        framework=row.framework,
        description=row.description,
        archived_at=row.archived_at,
    )


class SqlModelRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, model: Model) -> None:
        self._s.add(
            ModelRow(
                id=model.id,
                project_id=model.project_id,
                name=model.name,
                task=model.task.value,
                architecture=model.architecture,
                framework=model.framework,
                description=model.description,
            )
        )
        await self._s.flush()

    async def get(self, model_id: str) -> Model | None:
        return _model(await self._s.get(ModelRow, model_id))

    async def get_active_by_name(self, project_id: str, name: str) -> Model | None:
        row = (
            await self._s.execute(
                select(ModelRow).where(
                    ModelRow.project_id == project_id,
                    ModelRow.name == name,
                    ModelRow.archived_at.is_(None),
                )
            )
        ).scalar()
        return _model(row)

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
        query = select(ModelRow).order_by(ModelRow.id).limit(limit)
        if project_id:
            query = query.where(ModelRow.project_id == project_id)
        if task:
            query = query.where(ModelRow.task == task)
        if name:
            query = query.where(ModelRow.name == name)
        if not include_archived:
            query = query.where(ModelRow.archived_at.is_(None))
        if after_id:
            query = query.where(ModelRow.id > after_id)
        rows = (await self._s.execute(query)).scalars()
        return [m for r in rows if (m := _model(r)) is not None]

    async def archive(self, model_id: str, now: datetime) -> None:
        await self._s.execute(
            update(ModelRow).where(ModelRow.id == model_id).values(archived_at=now)
        )


def _version(row: ModelVersionRow | None) -> ModelVersion | None:
    if row is None:
        return None
    return ModelVersion(
        id=row.id,
        model_id=row.model_id,
        version=row.version,
        status=VersionStatus(row.status),
        source=VersionSource(row.source),
        created_at=row.created_at,
        source_ref=row.source_ref,
        artifact_uri=row.artifact_uri,
        artifact_digest=row.artifact_digest,
        size_bytes=row.size_bytes,
        format=row.format,
        quantization=row.quantization,
        context_length=row.context_length,
        required_gpu_memory_gib=(
            float(row.required_gpu_memory_gib) if row.required_gpu_memory_gib is not None else None
        ),
        supported_engines=tuple(row.supported_engines),
        base_version_id=row.base_version_id,
        adapter_type=row.adapter_type,
        license=row.license,
        registry_ref=dict(row.registry_ref) if row.registry_ref is not None else None,
        extra=dict(row.extra),
    )


def _version_values(v: ModelVersion) -> dict[str, object]:
    return {
        "status": v.status.value,
        "source": v.source.value,
        "source_ref": v.source_ref,
        "artifact_uri": v.artifact_uri,
        "artifact_digest": v.artifact_digest,
        "size_bytes": v.size_bytes,
        "format": v.format,
        "quantization": v.quantization,
        "context_length": v.context_length,
        "required_gpu_memory_gib": (
            Decimal(str(v.required_gpu_memory_gib))
            if v.required_gpu_memory_gib is not None
            else None
        ),
        "supported_engines": list(v.supported_engines),
        "base_version_id": v.base_version_id,
        "adapter_type": v.adapter_type,
        "license": v.license,
        "registry_ref": v.registry_ref,
        "extra": v.extra,
    }


def _approval(row: VersionApprovalRow) -> Approval:
    return Approval(
        row.version_id, row.environment, ApprovalStatus(row.status), row.decided_by, row.created_at
    )


class SqlVersionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get_approval(self, version_id: str, environment: str) -> Approval | None:
        row = await self._s.get(VersionApprovalRow, (version_id, environment))
        return _approval(row) if row else None

    async def set_approval(self, approval: Approval) -> None:
        row = await self._s.get(VersionApprovalRow, (approval.version_id, approval.environment))
        if row is None:
            self._s.add(
                VersionApprovalRow(
                    version_id=approval.version_id,
                    environment=approval.environment,
                    status=approval.status.value,
                    decided_by=approval.decided_by,
                    created_at=approval.decided_at,
                )
            )
        else:
            row.status = approval.status.value
            row.decided_by = approval.decided_by
            row.created_at = approval.decided_at
        await self._s.flush()

    async def list_approvals(self, version_id: str) -> list[Approval]:
        rows = (
            await self._s.execute(
                select(VersionApprovalRow)
                .where(VersionApprovalRow.version_id == version_id)
                .order_by(VersionApprovalRow.environment)
            )
        ).scalars()
        return [_approval(r) for r in rows]

    async def add(self, version: ModelVersion) -> None:
        self._s.add(
            ModelVersionRow(
                id=version.id,
                model_id=version.model_id,
                version=version.version,
                **_version_values(version),
            )
        )
        await self._s.flush()

    async def get(self, model_id: str, version: str) -> ModelVersion | None:
        row = (
            await self._s.execute(
                select(ModelVersionRow).where(
                    ModelVersionRow.model_id == model_id, ModelVersionRow.version == version
                )
            )
        ).scalar()
        return _version(row)

    async def get_by_id(self, version_id: str) -> ModelVersion | None:
        return _version(await self._s.get(ModelVersionRow, version_id))

    async def list_for_model(self, model_id: str) -> list[ModelVersion]:
        rows = (
            await self._s.execute(
                select(ModelVersionRow)
                .where(ModelVersionRow.model_id == model_id)
                .order_by(ModelVersionRow.id)
            )
        ).scalars()
        return [v for r in rows if (v := _version(r)) is not None]

    async def update(self, version: ModelVersion) -> None:
        await self._s.execute(
            update(ModelVersionRow)
            .where(ModelVersionRow.id == version.id)
            .values(**_version_values(version))
        )

    async def in_use(self, version_ids: list[str]) -> list[str]:
        if not version_ids:
            return []
        rows = await self._s.execute(
            select(DeploymentRow.model_version_id)
            .where(
                DeploymentRow.model_version_id.in_(version_ids),
                DeploymentRow.state != "TERMINATED",
            )
            .distinct()
        )
        return sorted(rows.scalars())


def _session(row: ModelUploadRow | None) -> UploadSession | None:
    if row is None:
        return None
    return UploadSession(
        id=row.id,
        version_id=row.version_id,
        status=UploadStatus(row.status),
        files=tuple(UploadFile(**f) for f in row.files),
        expires_at=row.expires_at,
        created_by=row.created_by,
    )


class SqlUploadRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def add(self, session: UploadSession) -> None:
        self._s.add(
            ModelUploadRow(
                id=session.id,
                version_id=session.version_id,
                status=session.status.value,
                files=[asdict(f) for f in session.files],
                expires_at=session.expires_at,
                created_by=session.created_by,
            )
        )
        await self._s.flush()

    async def get(self, upload_id: str) -> UploadSession | None:
        return _session(await self._s.get(ModelUploadRow, upload_id))

    async def update(self, session: UploadSession) -> None:
        await self._s.execute(
            update(ModelUploadRow)
            .where(ModelUploadRow.id == session.id)
            .values(status=session.status.value, files=[asdict(f) for f in session.files])
        )

    async def list_open_for_version(self, version_id: str) -> list[UploadSession]:
        rows = (
            await self._s.execute(
                select(ModelUploadRow).where(
                    ModelUploadRow.version_id == version_id, ModelUploadRow.status == "open"
                )
            )
        ).scalars()
        return [s for r in rows if (s := _session(r)) is not None]
