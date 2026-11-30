"""Ports of the registry module."""

from collections.abc import AsyncIterator, Sequence
from typing import Protocol

from neuronix.core.errors import DependencyUnavailableError
from neuronix.registry.domain import CompletedPart, ObjectInfo, RegistrationInfo


class RegistryError(DependencyUnavailableError):
    code = "registry_error"


class ArtifactStore(Protocol):
    """S3-compatible object storage. All keys are relative to one configured bucket."""

    def uri(self, key: str) -> str: ...

    async def init_multipart(self, key: str) -> str:
        """Start a multipart upload and return its upload id."""
        ...

    def presign_part(self, key: str, upload_id: str, part_number: int, ttl_seconds: int) -> str:
        """URL a client outside the network can ``PUT`` one part to (signed for the public host)."""
        ...

    def presign_put(self, key: str, ttl_seconds: int) -> str: ...

    async def complete_multipart(
        self, key: str, upload_id: str, parts: Sequence[CompletedPart]
    ) -> None: ...

    async def abort_multipart(self, key: str, upload_id: str) -> None: ...

    async def stat(self, key: str) -> ObjectInfo | None: ...

    async def list(self, prefix: str) -> list[ObjectInfo]: ...

    async def put_stream(self, key: str, chunks: AsyncIterator[bytes]) -> ObjectInfo:
        """Store a stream (hub import). The returned info carries the content's sha256."""
        ...

    def read_stream(self, key: str) -> AsyncIterator[bytes]: ...

    async def delete_prefix(self, prefix: str) -> int: ...


class RegistryBackend(Protocol):
    """Optional external registry that mirrors versions. It is never read for decisions."""

    name: str

    async def on_version_registered(self, info: RegistrationInfo) -> dict[str, str] | None:
        """Mirror a ready version. Returns a reference to store, or None when disabled."""
        ...
