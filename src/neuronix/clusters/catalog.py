"""The set of cluster profiles this process knows about (declared by files; see ADR-0009)."""

from collections.abc import Iterable
from pathlib import Path

from neuronix.clusters.profile import ClusterProfile, ClusterProfileError, load_profiles
from neuronix.core.errors import NotFoundError


class ClusterCatalog:
    def __init__(self, profiles: Iterable[ClusterProfile] = ()) -> None:
        self._by_name: dict[str, ClusterProfile] = {}
        for profile in profiles:
            if profile.name in self._by_name:
                raise ClusterProfileError(f"Duplicate cluster profile name: {profile.name!r}")
            self._by_name[profile.name] = profile

    @classmethod
    def from_paths(cls, files: list[Path], directory: Path | None) -> "ClusterCatalog":
        return cls(load_profiles(files, directory))

    def get(self, name: str) -> ClusterProfile:
        try:
            return self._by_name[name]
        except KeyError:
            raise NotFoundError(f"cluster {name!r} is not configured") from None

    def find(self, name: str) -> ClusterProfile | None:
        return self._by_name.get(name)

    def all(self) -> list[ClusterProfile]:
        return [self._by_name[n] for n in sorted(self._by_name)]
