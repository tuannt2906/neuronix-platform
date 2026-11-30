"""``ClusterProfile``: every cluster-specific value, as validated configuration (ADR-0009).

One YAML document per cluster. A profile holds **no secrets, only references** (``SecretRef``).
Real profiles live outside this repository (private ops repo or Helm values); the repo only
ships local profiles and ``examples/*.example.yaml`` with placeholders.

The wire format is camelCase (Kubernetes style); Python attributes are snake_case.
"""

import hashlib
import json
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from neuronix.config.secrets import SecretRef
from neuronix.core.errors import ConfigurationError

API_VERSION = "neuronix.io/v1alpha1"
_DNS_LABEL = r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$"
_QUANTITY = r"^\d+(\.\d+)?(Ki|Mi|Gi|Ti|Pi|Ei|k|M|G|T|P|E)?$"


class ClusterProfileError(ConfigurationError):
    code = "cluster_profile_invalid"


class _Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", alias_generator=to_camel, populate_by_name=True, frozen=True
    )


class Metadata(_Model):
    name: str = Field(pattern=_DNS_LABEL)
    labels: dict[str, str] = Field(default_factory=dict)


class Access(_Model):
    """How the worker reaches the cluster API."""

    mode: Literal["in-cluster", "kubeconfig", "token"]
    credentials_ref: SecretRef | None = None
    context: str | None = None

    @model_validator(mode="after")
    def _credentials_required_unless_in_cluster(self) -> Self:
        if self.mode != "in-cluster" and not self.credentials_ref:
            raise ValueError(f"access.credentialsRef is required when mode is {self.mode!r}")
        return self


class Namespaces(_Model):
    workloads: str = Field(pattern=_DNS_LABEL)


class Images(_Model):
    registry: str | None = None
    pull_secrets: list[str] = Field(default_factory=list)


class Toleration(_Model):
    key: str | None = None
    operator: Literal["Exists", "Equal"] = "Equal"
    value: str | None = None
    effect: Literal["NoSchedule", "PreferNoSchedule", "NoExecute"] | None = None
    toleration_seconds: int | None = Field(default=None, ge=0)


class GpuClass(_Model):
    """A logical GPU class mapped to physical scheduling constraints."""

    name: str = Field(pattern=_DNS_LABEL)
    resource_name: str = Field(min_length=1)  # e.g. a device-plugin or MIG resource name
    memory_gib: float = Field(gt=0, alias="memoryGiB")
    node_selector: dict[str, str] = Field(default_factory=dict)
    tolerations: list[Toleration] = Field(default_factory=list)
    runtime_class_name: str | None = None
    max_gpus_per_replica: int = Field(default=1, ge=1)


class Cache(_Model):
    type: Literal["emptyDir", "pvc", "hostPath"] = "emptyDir"
    size_limit: str | None = Field(default=None, pattern=_QUANTITY)
    storage_class_name: str | None = None
    host_path: str | None = None

    @model_validator(mode="after")
    def _host_path_required(self) -> Self:
        if self.type == "hostPath" and not self.host_path:
            raise ValueError("modelStorage.cache.hostPath is required when type is 'hostPath'")
        return self


class ModelStorage(_Model):
    artifact_endpoint: str = Field(min_length=1)  # S3 endpoint as seen FROM this cluster
    credentials_secret: str | None = None  # Secret name inside the workloads namespace
    cache: Cache = Field(default_factory=Cache)


class Tls(_Model):
    secret_name: str | None = None


class GatewayRef(_Model):
    name: str
    namespace: str


class UpstreamAuth(_Model):
    token_ref: SecretRef | None = None


class Exposure(_Model):
    mode: Literal["service-dns", "ingress", "gateway-api"] = "service-dns"
    base_domain: str | None = None
    ingress_class_name: str | None = None
    gateway_ref: GatewayRef | None = None
    tls: Tls = Field(default_factory=Tls)
    upstream_auth: UpstreamAuth = Field(default_factory=UpstreamAuth)

    @model_validator(mode="after")
    def _mode_requirements(self) -> Self:
        if self.mode in ("ingress", "gateway-api") and not self.base_domain:
            raise ValueError(f"exposure.baseDomain is required when mode is {self.mode!r}")
        if self.mode == "gateway-api" and not self.gateway_ref:
            raise ValueError("exposure.gatewayRef is required when mode is 'gateway-api'")
        return self


class Docker(_Model):
    """Settings of the ``docker`` adapter (a single Docker host, for development)."""

    socket: str = "/var/run/docker.sock"
    network: str | None = None  # user-defined network to attach model containers to
    # network: reach containers by name inside `network`; host-port: publish on 127.0.0.1.
    endpoint_mode: Literal["network", "host-port"] = "network"


class Defaults(_Model):
    pod_security_context: dict[str, Any] = Field(default_factory=dict)
    priority_class_name: str | None = None
    extra_labels: dict[str, str] = Field(default_factory=dict)
    extra_annotations: dict[str, str] = Field(default_factory=dict)


class Limits(_Model):
    max_replicas_per_deployment: int = Field(default=8, ge=1)
    max_concurrent_deployments: int = Field(default=50, ge=1)


class Spec(_Model):
    adapter: Literal["kubernetes", "docker", "fake"]
    environment: str = Field(min_length=1)
    access: Access | None = None
    namespaces: Namespaces | None = None
    images: Images = Field(default_factory=Images)
    gpu_classes: list[GpuClass] = Field(default_factory=list)
    model_storage: ModelStorage | None = None
    exposure: Exposure = Field(default_factory=Exposure)
    defaults: Defaults = Field(default_factory=Defaults)
    limits: Limits = Field(default_factory=Limits)
    docker: Docker = Field(default_factory=Docker)

    @model_validator(mode="after")
    def _adapter_requirements(self) -> Self:
        if self.adapter == "kubernetes":
            missing = [
                name
                for name, value in (
                    ("access", self.access),
                    ("namespaces", self.namespaces),
                    ("modelStorage", self.model_storage),
                )
                if value is None
            ]
            if missing:
                raise ValueError(f"adapter 'kubernetes' requires: {', '.join(missing)}")
        elif self.exposure.mode != "service-dns":
            raise ValueError(f"adapter {self.adapter!r} only supports exposure.mode 'service-dns'")
        names = [c.name for c in self.gpu_classes]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"duplicate gpuClasses names: {', '.join(duplicates)}")
        return self


class ClusterProfile(_Model):
    api_version: Literal["neuronix.io/v1alpha1"]
    kind: Literal["ClusterProfile"]
    metadata: Metadata
    spec: Spec

    @property
    def name(self) -> str:
        return self.metadata.name

    def gpu_class(self, name: str) -> GpuClass | None:
        return next((c for c in self.spec.gpu_classes if c.name == name), None)

    def snapshot(self) -> dict[str, Any]:
        """Non-secret JSON-safe form (profiles only contain references), as stored in the DB."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)


def load_profile(path: Path) -> ClusterProfile:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ClusterProfileError(f"Cannot read cluster profile {path}") from exc
    except yaml.YAMLError as exc:
        raise ClusterProfileError(f"{path}: invalid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ClusterProfileError(f"{path}: a cluster profile must be a YAML mapping")
    try:
        return ClusterProfile.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
        )
        raise ClusterProfileError(f"{path}: {problems}") from exc


def load_profiles(
    files: Sequence[Path] = (), directory: Path | None = None
) -> list[ClusterProfile]:
    """Load explicit files plus all ``*.yaml``/``*.yml`` in ``directory``; names must be unique."""
    paths: list[Path] = list(files)
    if directory is not None:
        if not directory.is_dir():
            raise ClusterProfileError(f"Cluster profile directory not found: {directory}")
        paths.extend(sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")]))
    profiles = [load_profile(p) for p in paths]
    _ensure_unique(profiles)
    return profiles


def _ensure_unique(profiles: Iterable[ClusterProfile]) -> None:
    seen: set[str] = set()
    for profile in profiles:
        if profile.name in seen:
            raise ClusterProfileError(f"Duplicate cluster profile name: {profile.name!r}")
        seen.add(profile.name)


def profile_hash(profile: ClusterProfile) -> str:
    """Stable hash used to detect profile changes between worker polls."""
    canonical = json.dumps(profile.snapshot(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def profile_json_schema() -> dict[str, Any]:
    return ClusterProfile.model_json_schema(by_alias=True)
