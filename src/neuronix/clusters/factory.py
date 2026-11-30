"""Chooses the ClusterAdapter implementation for a profile."""

import os

from neuronix.clusters.adapters.docker import DockerClusterAdapter, FetcherConfig
from neuronix.clusters.adapters.fake import FakeClusterAdapter
from neuronix.clusters.adapters.kubernetes import (
    KubeApi,
    KubernetesClusterAdapter,
    build_httpx_client,
    in_cluster_connection,
    parse_kubeconfig,
)
from neuronix.clusters.ports import ClusterAdapter
from neuronix.clusters.profile import ClusterProfile
from neuronix.config.secrets import SecretProvider
from neuronix.core.errors import ConfigurationError


class DefaultClusterFactory:
    def __init__(
        self, *, fetcher: FetcherConfig | None = None, secrets: SecretProvider | None = None
    ) -> None:
        self._fetcher = fetcher
        self._secrets = secrets
        self._cache: dict[str, ClusterAdapter] = {}

    def for_cluster(self, profile: ClusterProfile) -> ClusterAdapter:
        """One adapter per cluster for the life of the process (they hold HTTP connections)."""
        if profile.name not in self._cache:
            self._cache[profile.name] = self._build(profile)
        return self._cache[profile.name]

    def _build(self, profile: ClusterProfile) -> ClusterAdapter:
        kind = profile.spec.adapter
        if kind == "docker":
            return DockerClusterAdapter(profile, fetcher=self._fetcher)
        if kind == "fake":
            return FakeClusterAdapter(profile)
        if kind == "kubernetes":
            return KubernetesClusterAdapter(
                profile,
                lambda: self._connect(profile),
                fetcher_image=self._fetcher.image if self._fetcher else None,
            )
        raise ConfigurationError(f"cluster adapter {kind!r} is not available in this build")

    async def _connect(self, profile: ClusterProfile) -> KubeApi:
        """Resolve credentials lazily, so a missing secret fails that cluster only."""
        access = profile.spec.access
        assert access is not None  # guaranteed by the kubernetes profile validation
        if access.mode == "in-cluster":
            conn = in_cluster_connection(dict(os.environ))
        else:
            if self._secrets is None:
                raise ConfigurationError("no secret provider is available for cluster credentials")
            assert access.credentials_ref is not None
            text = (await self._secrets.resolve(access.credentials_ref)).get_secret_value()
            conn = parse_kubeconfig(text, access.context)
        return KubeApi(build_httpx_client(conn))

    async def aclose(self) -> None:
        for adapter in self._cache.values():
            await adapter.aclose()
