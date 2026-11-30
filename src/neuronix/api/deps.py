"""Shared FastAPI dependencies: the service bundle and the authenticated principal."""

from dataclasses import dataclass
from typing import Annotated

import structlog
from fastapi import Depends, Header, Request

from neuronix.models.service import ModelService
from neuronix.security.domain import Principal
from neuronix.security.service import AuthService


@dataclass(frozen=True, slots=True)
class ApiServices:
    """Everything the routers need, built once by ``bootstrap``."""

    auth: AuthService
    models: ModelService


def get_services(request: Request) -> ApiServices:
    services: ApiServices = request.app.state.services
    return services


Services = Annotated[ApiServices, Depends(get_services)]


async def current_principal(
    services: Services,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    principal = await services.auth.authenticate(authorization)
    structlog.contextvars.bind_contextvars(principal_id=principal.id)
    return principal


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]
