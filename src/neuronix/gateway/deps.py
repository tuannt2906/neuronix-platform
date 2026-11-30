"""What the gateway routes need, built once by ``bootstrap``."""

from dataclasses import dataclass
from typing import Annotated

import structlog
from fastapi import Depends, Request

from neuronix.gateway.auth import Authenticator
from neuronix.gateway.limits import RateLimiter
from neuronix.gateway.metrics import InferenceMetrics
from neuronix.gateway.proxy import InferenceProxy
from neuronix.router.router import CachedEndpointRegistry, Router
from neuronix.security.domain import Action, Principal
from neuronix.security.service import Authorizer


@dataclass(frozen=True, slots=True)
class GatewayServices:
    authenticator: Authenticator
    router: Router
    registry: CachedEndpointRegistry
    proxy: InferenceProxy
    limiter: RateLimiter
    default_rpm: int = 0
    default_tpm: int = 0
    default_concurrency: int = 0
    slot_ttl_seconds: float = 900.0  # a leaked concurrency slot heals after this long
    metrics: InferenceMetrics | None = None
    max_body_bytes: int = 16 * 1024 * 1024
    authorizer: Authorizer = Authorizer()  # noqa: RUF009 - stateless


def get_services(request: Request) -> GatewayServices:
    services: GatewayServices = request.app.state.gateway
    return services


Services = Annotated[GatewayServices, Depends(get_services)]


async def current_principal(request: Request, services: Services) -> Principal:
    principal = await services.authenticator.authenticate(request.headers.get("authorization"))
    services.authorizer.require(principal, Action.INFERENCE_INVOKE, principal.project_id)
    structlog.contextvars.bind_contextvars(principal_id=principal.id)
    return principal


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]
