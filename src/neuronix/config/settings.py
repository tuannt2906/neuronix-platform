"""Platform settings (ADR-0010).

Precedence, lowest to highest:

1. code defaults (safe, local only)
2. ``<configs dir>/base.yaml``      (``NEURONIX_CONFIGS_DIR``, default ``./configs``)
3. the file named by ``NEURONIX_CONFIG_FILE``
4. environment variables ``NEURONIX__SECTION__KEY``
5. ``NEURONIX__SECTION__KEY_FILE`` variables whose value is a path to a file holding the value
6. explicit keyword arguments (tests)

Secrets are never stored here. Fields that hold credentials are ``SecretRef`` URIs.
"""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from neuronix.config.secrets import SecretRef
from neuronix.core.errors import ConfigurationError

ENV_PREFIX = "NEURONIX__"
CONFIG_FILE_ENV = "NEURONIX_CONFIG_FILE"
CONFIGS_DIR_ENV = "NEURONIX_CONFIGS_DIR"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DatabaseSettings(_Section):
    dsn_ref: SecretRef = "env://NEURONIX_DATABASE_URL"
    pool_size: int = Field(default=5, ge=1, le=100)
    max_overflow: int = Field(default=10, ge=0, le=200)
    echo: bool = False


class RedisSettings(_Section):
    url_ref: SecretRef = "env://NEURONIX_REDIS_URL"


class ObjectStorageSettings(_Section):
    """S3-compatible artifact store (RustFS locally, any S3 in production)."""

    endpoint_url: str | None = None  # reachable by the platform processes
    # Presigned URLs are signed for a host, so clients outside the network need their own endpoint.
    public_endpoint_url: str | None = None  # defaults to endpoint_url
    bucket: str = "neuronix-models"
    region: str = "us-east-1"
    access_key_ref: SecretRef | None = None
    secret_key_ref: SecretRef | None = None
    presign_ttl_seconds: int = Field(default=3600, ge=60, le=7 * 24 * 3600)
    part_size_mib: int = Field(default=64, ge=5, le=5 * 1024)  # also the single-PUT limit
    upload_session_ttl_seconds: int = Field(default=24 * 3600, ge=300)


class RegistrySettings(_Section):
    """Optional mirror of model versions into MLflow (ADR-0006). Postgres stays authoritative."""

    backend: Literal["none", "mlflow"] = "none"
    mlflow_tracking_uri: str | None = None
    mlflow_token_ref: SecretRef | None = None


class HubSettings(_Section):
    """Hugging Face-compatible hub used by model import. Disabled until an endpoint is set."""

    endpoint_url: str | None = None
    token_ref: SecretRef | None = None
    request_timeout_seconds: float = Field(default=60.0, gt=0)


class SecuritySettings(_Section):
    # HMAC key for API-key hashing. Rotating it invalidates every issued key.
    api_key_pepper_ref: SecretRef = "env://NEURONIX_API_KEY_PEPPER"
    last_used_update_seconds: int = Field(default=60, ge=1)


class RuntimeImage(_Section):
    """An engine image. Pin the tag you verified; there is deliberately no default."""

    repository: str
    tag: str
    command: list[str] = Field(default_factory=list)  # empty: the adapter's default entrypoint


class RuntimesSettings(_Section):
    mock: RuntimeImage | None = None
    fetcher: RuntimeImage | None = None  # the platform image: runs `neuronix model-fetch`
    vllm: RuntimeImage | None = None
    sglang: RuntimeImage | None = None
    triton: RuntimeImage | None = None


class ApiSettings(_Section):
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    docs_enabled: bool = True


class GatewaySettings(_Section):
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    docs_enabled: bool = True
    connect_timeout_seconds: float = Field(default=5.0, gt=0)
    first_byte_timeout_seconds: float = Field(default=120.0, gt=0)  # TTFT for streams
    idle_timeout_seconds: float = Field(default=60.0, gt=0)  # between stream chunks
    request_timeout_seconds: float = Field(default=600.0, gt=0)  # total, non-stream
    max_body_mib: int = Field(default=16, ge=1, le=512)
    max_retries: int = Field(default=2, ge=0, le=5)  # only before the first byte is sent
    inject_stream_usage: bool = True
    default_rpm: int = Field(default=0, ge=0)  # requests per minute per key; 0 = unlimited
    default_tpm: int = Field(default=0, ge=0)  # tokens per minute per key; 0 = unlimited
    default_concurrency: int = Field(
        default=0, ge=0
    )  # simultaneous requests per key; 0 = unlimited
    limiter_fail_open: bool = False  # when Redis is down: serve (True) or refuse (False)
    auth_cache_seconds: float = Field(default=30.0, ge=0)
    router_refresh_seconds: float = Field(default=5.0, gt=0)
    breaker_failures: int = Field(default=5, ge=1)
    breaker_cooldown_seconds: float = Field(default=30.0, gt=0)


class ApprovalSettings(_Section):
    """Promotion policy: clusters of these environments only run versions approved for them."""

    required_environments: list[str] = Field(default_factory=lambda: ["production"])


class ControllerSettings(_Section):
    resync_seconds: float = Field(default=5.0, gt=0)
    cluster_sync_seconds: float = Field(default=60.0, gt=0)
    concurrency: int = Field(default=8, ge=1, le=64)
    serving_check_timeout_seconds: float = Field(default=5.0, gt=0)


class WorkerSettings(_Section):
    metrics_host: str = "127.0.0.1"
    metrics_port: int = Field(default=9100, ge=1, le=65535)
    poll_interval_seconds: float = Field(default=1.0, gt=0)
    job_batch_size: int = Field(default=10, ge=1, le=100)
    job_lease_seconds: float = Field(default=300.0, gt=0)
    job_max_attempts: int = Field(default=5, ge=1, le=50)
    job_backoff_base_seconds: float = Field(default=5.0, gt=0)
    job_backoff_cap_seconds: float = Field(default=300.0, gt=0)
    leader_lock_name: str = "neuronix.controller"
    leader_retry_seconds: float = Field(default=5.0, gt=0)
    leader_heartbeat_seconds: float = Field(default=5.0, gt=0)


class ClusterSourceSettings(_Section):
    """Where cluster profiles are read from. Parsing lives in ``neuronix.clusters.profile``."""

    profile_files: list[Path] = Field(default_factory=list)
    profile_dir: Path | None = None


class ObservabilitySettings(_Section):
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "console"] = "json"
    readiness_timeout_seconds: float = Field(default=2.0, gt=0)


class _FileSuffixSource(PydanticBaseSettingsSource):
    """``NEURONIX__A__B_FILE=/path`` sets ``a.b`` to the (stripped) content of /path."""

    def __init__(self, settings_cls: type[BaseSettings], environ: Mapping[str, str]) -> None:
        super().__init__(settings_cls)
        self._environ = environ

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # unused: __call__ builds the whole mapping

    def __call__(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for raw_key, path in self._environ.items():
            key = raw_key.upper()
            if not (key.startswith(ENV_PREFIX) and key.endswith("_FILE")):
                continue
            parts = key.removeprefix(ENV_PREFIX).removesuffix("_FILE").lower().split("__")
            try:
                value = Path(path).read_text(encoding="utf-8").removesuffix("\n")
            except OSError as exc:
                raise ConfigurationError(f"Cannot read {raw_key} file {path!r}") from exc
            node = result
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = value
        return result


class _PlainEnvSource(EnvSettingsSource):
    """Standard env source, minus ``*_FILE`` variables (those are handled by _FileSuffixSource).

    Consequence: no settings field name may end in ``_file``.
    """

    def _load_env_vars(self) -> Mapping[str, str | None]:
        return {
            k: v for k, v in super()._load_env_vars().items() if not k.lower().endswith("_file")
        }


def _config_files(environ: Mapping[str, str]) -> list[Path]:
    configs_dir = Path(environ.get(CONFIGS_DIR_ENV, "configs"))
    files = [configs_dir / "base.yaml"]
    explicit = environ.get(CONFIG_FILE_ENV)
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise ConfigurationError(f"{CONFIG_FILE_ENV} points to a missing file: {explicit}")
        files.append(path)
    return files


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_nested_delimiter="__",
        extra="forbid",
        case_sensitive=False,
    )

    env: Literal["development", "staging", "production", "test"] = "development"
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    redis: RedisSettings = Field(default_factory=RedisSettings)
    storage: ObjectStorageSettings = Field(default_factory=ObjectStorageSettings)
    registry: RegistrySettings = Field(default_factory=RegistrySettings)
    runtimes: RuntimesSettings = Field(default_factory=RuntimesSettings)
    hub: HubSettings = Field(default_factory=HubSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    api: ApiSettings = Field(default_factory=ApiSettings)
    gateway: GatewaySettings = Field(default_factory=GatewaySettings)
    worker: WorkerSettings = Field(default_factory=WorkerSettings)
    controller: ControllerSettings = Field(default_factory=ControllerSettings)
    approvals: ApprovalSettings = Field(default_factory=ApprovalSettings)
    clusters: ClusterSourceSettings = Field(default_factory=ClusterSourceSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        environ = os.environ
        return (
            init_settings,
            _FileSuffixSource(settings_cls, environ),
            _PlainEnvSource(settings_cls),
            YamlConfigSettingsSource(settings_cls, yaml_file=_config_files(environ)),
        )


def _field_paths(model: type[BaseModel], prefix: tuple[str, ...] = ()) -> set[str]:
    """Every settable path as ``a__b`` (sections and leaves; a section may be set as JSON)."""
    paths: set[str] = set()
    for name, field in model.model_fields.items():
        path = (*prefix, name)
        paths.add("__".join(path))
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            paths |= _field_paths(annotation, path)
    return paths


def unknown_env_vars(environ: Mapping[str, str]) -> list[str]:
    """``NEURONIX__...`` variables that match no setting. A typo here would otherwise be ignored
    silently and the platform would run with a default the operator believes they changed."""
    valid = _field_paths(Settings)
    unknown = []
    for raw_key in environ:
        key = raw_key.upper()
        if not key.startswith(ENV_PREFIX):
            continue
        path = key.removeprefix(ENV_PREFIX).removesuffix("_FILE").lower()
        if path not in valid:
            unknown.append(raw_key)
    return sorted(unknown)


def load_settings(**overrides: Any) -> Settings:
    """Load settings using the layering above. ``overrides`` win over everything."""
    unknown = unknown_env_vars(os.environ)
    if unknown:
        raise ConfigurationError(
            "Unknown configuration environment variable(s): " + ", ".join(unknown)
        )
    return Settings(**overrides)
