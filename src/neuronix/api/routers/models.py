"""``/api/v1/models``: models, versions, direct-to-S3 uploads and hub import."""

from typing import Annotated

from fastapi import APIRouter, Query, Response, status

from neuronix.api.deps import CurrentPrincipal, Services
from neuronix.api.schemas import (
    ApprovalIn,
    ApprovalOut,
    ImportIn,
    ImportOut,
    ModelCreate,
    ModelDetailOut,
    ModelOut,
    UploadCompleteIn,
    UploadInitIn,
    UploadInitOut,
    VersionCreate,
    VersionOut,
)
from neuronix.core.pagination import Page
from neuronix.models.domain import ApprovalStatus, FileSpec, VersionSource
from neuronix.registry.domain import CompletedPart

router = APIRouter(prefix="/api/v1/models", tags=["models"])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=ModelOut)
async def create_model(body: ModelCreate, services: Services, actor: CurrentPrincipal) -> ModelOut:
    model = await services.models.create_model(
        actor,
        name=body.name,
        task=body.task,
        project_id=body.project_id,
        architecture=body.architecture,
        framework=body.framework,
        description=body.description,
    )
    return ModelOut.of(model)


@router.get("", response_model=Page[ModelOut])
async def list_models(
    services: Services,
    actor: CurrentPrincipal,
    task: str | None = None,
    name: str | None = None,
    project_id: str | None = None,
    include_archived: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> Page[ModelOut]:
    models, next_cursor = await services.models.list_models(
        actor,
        project_id=project_id,
        task=task,
        name=name,
        include_archived=include_archived,
        limit=limit,
        cursor=cursor,
    )
    return Page[ModelOut](items=[ModelOut.of(m) for m in models], next_cursor=next_cursor)


@router.get("/{model_id}", response_model=ModelDetailOut)
async def get_model(model_id: str, services: Services, actor: CurrentPrincipal) -> ModelDetailOut:
    detail = await services.models.get_model(actor, model_id)
    return ModelDetailOut(
        model=ModelOut.of(detail.model), versions=[VersionOut.of(v) for v in detail.versions]
    )


@router.delete("/{model_id}", status_code=status.HTTP_204_NO_CONTENT)
async def archive_model(model_id: str, services: Services, actor: CurrentPrincipal) -> Response:
    await services.models.archive_model(actor, model_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{model_id}/versions", status_code=status.HTTP_201_CREATED, response_model=VersionOut)
async def create_version(
    model_id: str, body: VersionCreate, services: Services, actor: CurrentPrincipal
) -> VersionOut:
    version = await services.models.create_version(
        actor,
        model_id,
        version=body.version,
        source=VersionSource(body.source),
        format=body.format,
        quantization=body.quantization,
        context_length=body.context_length,
        required_gpu_memory_gib=body.required_gpu_memory_gib,
        supported_engines=body.supported_engines,
        base_version_id=body.base_version_id,
        adapter_type=body.adapter_type,
        license=body.license,
        extra=body.extra,
    )
    return VersionOut.of(version)


@router.get("/{model_id}/versions", response_model=list[VersionOut])
async def list_versions(
    model_id: str, services: Services, actor: CurrentPrincipal
) -> list[VersionOut]:
    return [VersionOut.of(v) for v in await services.models.list_versions(actor, model_id)]


@router.post(
    "/{model_id}/versions/{version}/approvals",
    status_code=status.HTTP_201_CREATED,
    response_model=ApprovalOut,
)
async def decide_approval(
    model_id: str, version: str, body: ApprovalIn, services: Services, actor: CurrentPrincipal
) -> ApprovalOut:
    decision = ApprovalStatus(body.decision)
    return ApprovalOut.of(
        await services.models.decide_approval(actor, model_id, version, body.environment, decision)
    )


@router.get("/{model_id}/versions/{version}/approvals", response_model=list[ApprovalOut])
async def list_approvals(
    model_id: str, version: str, services: Services, actor: CurrentPrincipal
) -> list[ApprovalOut]:
    approvals = await services.models.list_approvals(actor, model_id, version)
    return [ApprovalOut.of(a) for a in approvals]


@router.get("/{model_id}/versions/{version}", response_model=VersionOut)
async def get_version(
    model_id: str, version: str, services: Services, actor: CurrentPrincipal
) -> VersionOut:
    return VersionOut.of(await services.models.get_version(actor, model_id, version))


@router.post(
    "/{model_id}/versions/{version}/uploads",
    status_code=status.HTTP_201_CREATED,
    response_model=UploadInitOut,
)
async def init_upload(
    model_id: str, version: str, body: UploadInitIn, services: Services, actor: CurrentPrincipal
) -> UploadInitOut:
    init = await services.models.init_upload(
        actor,
        model_id,
        version,
        [FileSpec(path=f.path, size=f.size, sha256=f.sha256) for f in body.files],
    )
    return UploadInitOut.of(init)


@router.post(
    "/{model_id}/versions/{version}/uploads/{upload_id}/complete", response_model=VersionOut
)
async def complete_upload(
    model_id: str,
    version: str,
    upload_id: str,
    body: UploadCompleteIn,
    services: Services,
    actor: CurrentPrincipal,
) -> VersionOut:
    parts = {f.path: [CompletedPart(p.part_number, p.etag) for p in f.parts] for f in body.files}
    updated = await services.models.complete_upload(actor, model_id, version, upload_id, parts)
    return VersionOut.of(updated)


@router.delete(
    "/{model_id}/versions/{version}/uploads/{upload_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def abort_upload(
    model_id: str, version: str, upload_id: str, services: Services, actor: CurrentPrincipal
) -> Response:
    await services.models.abort_upload(actor, model_id, version, upload_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{model_id}/versions/{version}/import",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ImportOut,
)
async def import_from_hub(
    model_id: str, version: str, body: ImportIn, services: Services, actor: CurrentPrincipal
) -> ImportOut:
    version_id = await services.models.start_hub_import(
        actor, model_id, version, repo_id=body.repo_id, revision=body.revision, include=body.include
    )
    return ImportOut(version_id=version_id)
