"""Construction of the application services from settings and resolved secrets."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from neuronix.api.deps import ApiServices
from neuronix.clusters.adapters.docker import FetcherConfig
from neuronix.clusters.catalog import ClusterCatalog
from neuronix.clusters.factory import DefaultClusterFactory
from neuronix.clusters.ports import ClusterAdapterFactory
from neuronix.config.secrets import SecretProvider
from neuronix.config.settings import RuntimeImage, Settings
from neuronix.core.clock import Clock
from neuronix.core.errors import ConfigurationError
from neuronix.database.uow import SqlUnitOfWork
from neuronix.deployment.clusters import ClusterService
from neuronix.deployment.metrics import DeploymentMetrics
from neuronix.deployment.reconciler import DeploymentReconciler, RuntimeImageConfig
from neuronix.deployment.service import DeploymentService
from neuronix.models.adapters.hf import DisabledHub, HuggingFaceHub
from neuronix.models.handlers import ArtifactVerifyHandler, HubImportHandler, RegistrySyncHandler
from neuronix.models.ports import HubClient
from neuronix.models.service import ModelService, ModelServiceConfig
from neuronix.registry.adapters.mlflow import MlflowRegistryBackend
from neuronix.registry.adapters.null import NullRegistryBackend
from neuronix.registry.adapters.s3 import S3ArtifactStore
from neuronix.registry.ports import ArtifactStore, RegistryBackend
from neuronix.router.aliases import AliasService
from neuronix.router.notify import NullNotifier, RedisEndpointNotifier
from neuronix.router.usage import UsageService
from neuronix.runtimes.domain import ImageRef
from neuronix.runtimes.http import HttpxServingHttp
from neuronix.runtimes.ports import ServingHttp
from neuronix.runtimes.registry import RuntimeRegistry
from neuronix.security.service import AuthService
from neuronix.workers.ports import JobHandler


@dataclass
class Built:
    """Services plus the things that must be closed on shutdown."""

    services: ApiServices
    handlers: list[JobHandler]
    store: ArtifactStore
    reconciler: DeploymentReconciler
    catalog: ClusterCatalog
    closers: list[Any] = field(default_factory=list)


async def _secret(provider: SecretProvider, ref: str | None, what: str) -> str:
    if not ref:
        raise ConfigurationError(f"{what} is not configured")
    return (await provider.resolve(ref)).get_secret_value()


def _image(cfg: RuntimeImage) -> RuntimeImageConfig:
    return RuntimeImageConfig(ImageRef(cfg.repository, cfg.tag), tuple(cfg.command))


async def build_services(
    settings: Settings,
    provider: SecretProvider,
    session_factory: async_sessionmaker[AsyncSession],
    clock: Clock,
    redis: Any | None = None,
    *,
    factory: ClusterAdapterFactory | None = None,
    serving_http: ServingHttp | None = None,
    deployment_metrics: DeploymentMetrics | None = None,
) -> Built:
    """Wire the services. ``factory`` and ``serving_http`` replace the cluster adapters and the
    readiness HTTP client (used by tests to run the whole platform without a cluster)."""
    st = settings.storage
    if not st.endpoint_url:
        raise ConfigurationError("storage.endpoint_url is not configured")
    access_key = await _secret(provider, st.access_key_ref, "storage.access_key_ref")
    secret_key = await _secret(provider, st.secret_key_ref, "storage.secret_key_ref")
    store = S3ArtifactStore(
        bucket=st.bucket,
        endpoint_url=st.endpoint_url,
        public_endpoint_url=st.public_endpoint_url,
        access_key=access_key,
        secret_key=secret_key,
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

    # ---- serving: clusters, runtimes, deployments --------------------------------------
    catalog = ClusterCatalog.from_paths(
        [Path(p) for p in settings.clusters.profile_files],
        Path(settings.clusters.profile_dir) if settings.clusters.profile_dir else None,
    )
    runtimes = RuntimeRegistry()
    images = {
        name: _image(cfg)
        for name in ("mock", "vllm", "sglang", "triton")
        if (cfg := getattr(settings.runtimes, name)) is not None
    }
    fetcher = None
    if settings.runtimes.fetcher is not None:
        fetcher = FetcherConfig(
            image=ImageRef(settings.runtimes.fetcher.repository, settings.runtimes.fetcher.tag),
            env={
                "NEURONIX__STORAGE__ENDPOINT_URL": st.endpoint_url,
                "NEURONIX__STORAGE__REGION": st.region,
                "NEURONIX__STORAGE__ACCESS_KEY_REF": "env://S3_ACCESS_KEY",
                "NEURONIX__STORAGE__SECRET_KEY_REF": "env://S3_SECRET_KEY",
                "S3_ACCESS_KEY": access_key,
                "S3_SECRET_KEY": secret_key,
            },
        )
    if factory is None:
        default_factory = DefaultClusterFactory(fetcher=fetcher, secrets=provider)
        closers.append(default_factory)
        factory = default_factory
    if serving_http is None:
        default_http = HttpxServingHttp()
        closers.append(default_http)
        serving_http = default_http
    notifier = RedisEndpointNotifier(redis) if redis is not None else NullNotifier()
    reconciler = DeploymentReconciler(
        uow_factory=uow,
        runtimes=runtimes,
        catalog=catalog,
        factory=factory,
        images=images,
        http=serving_http,
        publisher=notifier,
        clock=clock,
        concurrency=settings.controller.concurrency,
        metrics=deployment_metrics,
    )
    configured = frozenset(images)
    services = ApiServices(
        auth=auth,
        models=models,
        deployments=DeploymentService(
            uow_factory=uow,
            runtimes=runtimes,
            catalog=catalog,
            configured_engines=configured,
            clock=clock,
            approval_environments=frozenset(settings.approvals.required_environments),
        ),
        aliases=AliasService(uow_factory=uow, clock=clock),
        clusters=ClusterService(uow_factory=uow, catalog=catalog),
        usage=UsageService(uow_factory=uow, clock=clock),
        runtimes=runtimes,
        configured_engines=configured,
    )
    return Built(services, handlers, store, reconciler, catalog, closers)
