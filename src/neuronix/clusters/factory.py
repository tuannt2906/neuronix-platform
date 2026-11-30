"""Chooses the ClusterAdapter implementation for a profile."""

from neuronix.clusters.adapters.docker import DockerClusterAdapter, FetcherConfig
from neuronix.clusters.adapters.fake import FakeClusterAdapter
from neuronix.clusters.ports import ClusterAdapter
from neuronix.clusters.profile import ClusterProfile
from neuronix.core.errors import ConfigurationError


class DefaultClusterFactory:
    def __init__(self, *, fetcher: FetcherConfig | None = None) -> None:
        self._fetcher = fetcher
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
        raise ConfigurationError(f"cluster adapter {kind!r} is not available in this build")

    async def aclose(self) -> None:
        for adapter in self._cache.values():
            await adapter.aclose()
