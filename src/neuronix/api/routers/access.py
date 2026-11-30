"""``/api/v1``: the caller's identity, API keys and the audit log."""

from typing import Annotated

from fastapi import APIRouter, Query, Response, status

from neuronix.api.deps import CurrentPrincipal, Services
from neuronix.api.schemas import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyOut,
    ApiKeyRotate,
    AuditOut,
    MeOut,
)

router = APIRouter(prefix="/api/v1", tags=["access"])


@router.get("/me", response_model=MeOut)
async def me(actor: CurrentPrincipal) -> MeOut:
    return MeOut.of(actor)


@router.post("/api-keys", status_code=status.HTTP_201_CREATED, response_model=ApiKeyCreated)
async def create_api_key(
    body: ApiKeyCreate, services: Services, actor: CurrentPrincipal
) -> ApiKeyCreated:
    created = await services.auth.create_api_key(
        actor,
        project_id=body.project_id or actor.project_id,
        name=body.name,
        scopes=frozenset(body.scopes) if body.scopes else None,
        expires_in_days=body.expires_in_days,
        service_account=body.service_account,
        role=body.role,
        quota={str(k): v for k, v in body.quota.items()} if body.quota else None,
    )
    return ApiKeyCreated(**ApiKeyOut.of(created.record).model_dump(), key=created.full_key)


@router.post(
    "/api-keys/{key_id}/rotate",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiKeyCreated,
)
async def rotate_api_key(
    key_id: str, services: Services, actor: CurrentPrincipal, body: ApiKeyRotate | None = None
) -> ApiKeyCreated:
    """Issue a replacement key; the old one keeps working for ``grace_hours`` (0 revokes it now)."""
    rotated = await services.auth.rotate_api_key(
        actor, key_id, grace_hours=(body or ApiKeyRotate()).grace_hours
    )
    return ApiKeyCreated(**ApiKeyOut.of(rotated.record).model_dump(), key=rotated.full_key)


@router.get("/api-keys", response_model=list[ApiKeyOut])
async def list_api_keys(
    services: Services, actor: CurrentPrincipal, project_id: str | None = None
) -> list[ApiKeyOut]:
    keys = await services.auth.list_api_keys(actor, project_id or actor.project_id)
    return [ApiKeyOut.of(k) for k in keys]


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(key_id: str, services: Services, actor: CurrentPrincipal) -> Response:
    await services.auth.revoke_api_key(actor, key_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/audit-logs", response_model=list[AuditOut])
async def audit_logs(
    services: Services,
    actor: CurrentPrincipal,
    action: str | None = None,
    project_id: str | None = None,
    before_id: int | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[AuditOut]:
    records = await services.auth.list_audit(
        actor, limit=limit, before_id=before_id, action=action, project_id=project_id
    )
    return [AuditOut.of(r) for r in records]
