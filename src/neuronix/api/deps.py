"""Shared FastAPI dependencies: the service bundle and the authenticated principal."""

from dataclasses import dataclass
from typing import Annotated

import structlog
from fastapi import Depends, Header, Request

from neuronix.deployment.clusters import ClusterService
from neuronix.deployment.service import DeploymentService
from neuronix.models.service import ModelService
from neuronix.router.aliases import AliasService
from neuronix.router.usage import UsageService
from neuronix.runtimes.registry import RuntimeRegistry
from neuronix.security.domain import Principal
from neuronix.security.service import Authorizer, AuthService


@dataclass(frozen=True, slots=True)
class ApiServices:
    """Everything the routers need, built once by ``bootstrap``."""

    auth: AuthService
    models: ModelService
    deployments: DeploymentService
    aliases: AliasService
    clusters: ClusterService
    usage: UsageService
    runtimes: RuntimeRegistry
    configured_engines: frozenset[str] = frozenset()
    authorizer: Authorizer = Authorizer()  # noqa: RUF009 - stateless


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
