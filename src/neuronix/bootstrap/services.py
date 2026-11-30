"""Construction of the application services from settings and resolved secrets."""

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from neuronix.api.deps import ApiServices
from neuronix.config.secrets import SecretProvider
from neuronix.config.settings import Settings
from neuronix.core.clock import Clock
from neuronix.core.errors import ConfigurationError
from neuronix.database.uow import SqlUnitOfWork
from neuronix.models.adapters.hf import DisabledHub, HuggingFaceHub
from neuronix.models.handlers import ArtifactVerifyHandler, HubImportHandler, RegistrySyncHandler
from neuronix.models.ports import HubClient
from neuronix.models.service import ModelService, ModelServiceConfig
from neuronix.registry.adapters.mlflow import MlflowRegistryBackend
from neuronix.registry.adapters.null import NullRegistryBackend
from neuronix.registry.adapters.s3 import S3ArtifactStore
from neuronix.registry.ports import ArtifactStore, RegistryBackend
from neuronix.security.service import AuthService
from neuronix.workers.ports import JobHandler


@dataclass
class Built:
    """Services plus the things that must be closed on shutdown."""

    services: ApiServices
    handlers: list[JobHandler]
    store: ArtifactStore
    closers: list[Any] = field(default_factory=list)


async def _secret(provider: SecretProvider, ref: str | None, what: str) -> str:
    if not ref:
        raise ConfigurationError(f"{what} is not configured")
    return (await provider.resolve(ref)).get_secret_value()


async def build_services(
    settings: Settings,
    provider: SecretProvider,
    session_factory: async_sessionmaker[AsyncSession],
    clock: Clock,
) -> Built:
    st = settings.storage
    if not st.endpoint_url:
        raise ConfigurationError("storage.endpoint_url is not configured")
    store = S3ArtifactStore(
        bucket=st.bucket,
        endpoint_url=st.endpoint_url,
        public_endpoint_url=st.public_endpoint_url,
        access_key=await _secret(provider, st.access_key_ref, "storage.access_key_ref"),
        secret_key=await _secret(provider, st.secret_key_ref, "storage.secret_key_ref"),
        region=st.region,
    )

    closers: list[Any] = []
    registry: RegistryBackend = NullRegistryBackend()
    if settings.registry.backend == "mlflow":
        if not settings.registry.mlflow_tracking_uri:
            raise ConfigurationError("registry.mlflow_tracking_uri is not configured")
        token = (
            await _secret(provider, settings.registry.mlflow_token_ref, "mlflow token")
            if settings.registry.mlflow_token_ref
            else None
        )
        mlflow = MlflowRegistryBackend(
            tracking_uri=settings.registry.mlflow_tracking_uri, token=token
        )
        closers.append(mlflow)
        registry = mlflow

    hub: HubClient = DisabledHub()
    if settings.hub.endpoint_url:
        token = (
            await _secret(provider, settings.hub.token_ref, "hub token")
            if settings.hub.token_ref
            else None
        )
        real_hub = HuggingFaceHub(
            endpoint_url=settings.hub.endpoint_url,
            token=token,
            timeout=settings.hub.request_timeout_seconds,
        )
        closers.append(real_hub)
        hub = real_hub

    def uow() -> SqlUnitOfWork:
        return SqlUnitOfWork(session_factory)

    pepper = await _secret(provider, settings.security.api_key_pepper_ref, "api key pepper")
    auth = AuthService(
        uow_factory=uow,
        pepper=pepper,
        env=settings.env,
        clock=clock,
        last_used_update_seconds=settings.security.last_used_update_seconds,
    )
    models = ModelService(
        uow_factory=uow,
        store=store,
        registry=registry,
        clock=clock,
        config=ModelServiceConfig(
            part_size_bytes=st.part_size_mib * 1024 * 1024,
            presign_ttl_seconds=st.presign_ttl_seconds,
            upload_ttl_seconds=st.upload_session_ttl_seconds,
            registry_sync=registry.name != "none",
            job_max_attempts=settings.worker.job_max_attempts,
        ),
    )
    handlers: list[JobHandler] = [
        HubImportHandler(models, hub),
        ArtifactVerifyHandler(models),
        RegistrySyncHandler(models),
    ]
    return Built(ApiServices(auth=auth, models=models), handlers, store, closers)
