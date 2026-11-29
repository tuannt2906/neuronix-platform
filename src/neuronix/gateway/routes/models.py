"""``GET /v1/models``.

Phase 1: always an empty list. From Phase 3 it lists the names that resolve to at least one
ready endpoint for the caller's project (see docs/api/contracts.md).
"""

from typing import Any

from fastapi import APIRouter

router = APIRouter(tags=["models"])


@router.get("/v1/models")
async def list_models() -> dict[str, Any]:
    return {"object": "list", "data": []}
