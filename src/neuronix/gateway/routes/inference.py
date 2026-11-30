"""``/v1/chat/completions``, ``/v1/completions``, ``/v1/embeddings`` and ``/v1/models``."""

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from neuronix.core.context import current_request_id
from neuronix.core.errors import InvalidRequestError, RateLimitedError, RequestTooLargeError
from neuronix.gateway.deps import CurrentPrincipal, GatewayServices, Services

router = APIRouter(tags=["inference"])


async def _read_json(request: Request, limit: int) -> dict[str, Any]:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise RequestTooLargeError(f"the request body exceeds {limit} bytes")
    size, parts = 0, []
    async for chunk in request.stream():  # cap what we hold even if Content-Length lied
        size += len(chunk)
        if size > limit:
            raise RequestTooLargeError(f"the request body exceeds {limit} bytes")
        parts.append(chunk)
    try:
        body = json.loads(b"".join(parts))
    except ValueError as exc:
        raise InvalidRequestError("the request body is not valid JSON") from exc
    if not isinstance(body, dict):
        raise InvalidRequestError("the request body must be a JSON object")
    return body


async def _handle(
    request: Request, services: GatewayServices, principal: Any, endpoint: str, path: str
) -> Response:
    key = principal.key_id or ""
    rpm = (principal.rate_limit_rpm or services.default_rpm) if key else 0
    tpm = (principal.tpm_limit or services.default_tpm) if key else 0
    concurrency = (principal.concurrency_limit or services.default_concurrency) if key else 0
    limiter = services.limiter
    slot = ""
    settled = False

    async def settle(tokens: int) -> None:
        """Runs once, however the request ends: record its tokens, free its slot."""
        nonlocal settled
        if settled:
            return
        settled = True
        if tpm:
            await limiter.add_tokens(key, tokens)
        if concurrency and slot:
            await limiter.release(key, slot)

    try:
        if rpm:
            await limiter.check(key, rpm)
        if tpm:
            await limiter.check_tokens(key, tpm)
        if concurrency:
            slot = await limiter.acquire(key, concurrency, services.slot_ttl_seconds)
    except RateLimitedError as exc:
        if services.metrics is not None:
            services.metrics.quota_rejections.labels(exc.code).inc()
        raise
    try:
        body = await _read_json(request, services.max_body_bytes)
        model = body.get("model")
        if not isinstance(model, str) or not model:
            raise InvalidRequestError("'model' is required", code="invalid_request")
        return await services.proxy.forward(
            principal=principal,
            endpoint=endpoint,
            path=path,
            body=body,
            model=model,
            request_id=current_request_id(),
            settle=settle if (tpm or concurrency) else None,
        )
    except BaseException:
        await settle(0)  # a no-op when the proxy already settled
        raise


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request, services: Services, principal: CurrentPrincipal
) -> Response:
    return await _handle(request, services, principal, "chat", "/v1/chat/completions")


@router.post("/v1/completions")
async def completions(
    request: Request, services: Services, principal: CurrentPrincipal
) -> Response:
    return await _handle(request, services, principal, "completion", "/v1/completions")


@router.post("/v1/embeddings")
async def embeddings(request: Request, services: Services, principal: CurrentPrincipal) -> Response:
    return await _handle(request, services, principal, "embedding", "/v1/embeddings")


@router.get("/v1/models")
async def list_models(services: Services, principal: CurrentPrincipal) -> dict[str, Any]:
    names = services.registry.snapshot().visible_names(principal.project_id)
    return {
        "object": "list",
        "data": [{"id": n, "object": "model", "owned_by": principal.project_id} for n in names],
    }
