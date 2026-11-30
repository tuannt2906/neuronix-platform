"""In-memory ArtifactStore for tests. It also plays the *client* side of presigned uploads."""

import hashlib
import secrets
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field

from neuronix.core.errors import InvalidRequestError, NotFoundError
from neuronix.registry.domain import CompletedPart, ObjectInfo

_MIN_PART = 5 * 1024 * 1024  # S3 rule; relaxed here so tests can use tiny parts
CHUNK = 1024 * 1024


@dataclass
class _Upload:
    key: str
    parts: dict[int, bytes] = field(default_factory=dict)


class InMemoryArtifactStore:
    def __init__(self, bucket: str = "test-bucket", *, enforce_min_part_size: bool = False) -> None:
        self.bucket = bucket
        self.objects: dict[str, bytes] = {}
        self.uploads: dict[str, _Upload] = {}
        self._enforce_min = enforce_min_part_size

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    async def init_multipart(self, key: str) -> str:
        upload_id = secrets.token_hex(8)
        self.uploads[upload_id] = _Upload(key)
        return upload_id

    def presign_part(self, key: str, upload_id: str, part_number: int, ttl_seconds: int) -> str:
        return f"memory://{self.bucket}/{key}?uploadId={upload_id}&partNumber={part_number}"

    def presign_put(self, key: str, ttl_seconds: int) -> str:
        return f"memory://{self.bucket}/{key}"

    # --- the client side of a presigned upload (what ``curl -T`` would do) ---
    def client_put_part(self, upload_id: str, part_number: int, data: bytes) -> str:
        self.uploads[upload_id].parts[part_number] = data
        return hashlib.md5(data, usedforsecurity=False).hexdigest()

    def client_put_object(self, key: str, data: bytes) -> str:
        self.objects[key] = data
        return hashlib.md5(data, usedforsecurity=False).hexdigest()

    async def complete_multipart(
        self, key: str, upload_id: str, parts: Sequence[CompletedPart]
    ) -> None:
        upload = self.uploads.get(upload_id)
        if upload is None or upload.key != key:
            raise NotFoundError("unknown upload")
        ordered = sorted(parts, key=lambda p: p.part_number)
        if [p.part_number for p in ordered] != sorted(upload.parts):
            raise InvalidRequestError("parts do not match what was uploaded")
        for part in ordered[:-1]:
            if self._enforce_min and len(upload.parts[part.part_number]) < _MIN_PART:
                raise InvalidRequestError("part too small")
        self.objects[key] = b"".join(upload.parts[p.part_number] for p in ordered)
        del self.uploads[upload_id]

    async def abort_multipart(self, key: str, upload_id: str) -> None:
        self.uploads.pop(upload_id, None)

    async def stat(self, key: str) -> ObjectInfo | None:
        data = self.objects.get(key)
        if data is None:
            return None
        return ObjectInfo(
            key=key, size=len(data), etag=hashlib.md5(data, usedforsecurity=False).hexdigest()
        )

    async def list(self, prefix: str) -> list[ObjectInfo]:
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        return [ObjectInfo(key=k, size=len(self.objects[k])) for k in keys]

    async def put_stream(self, key: str, chunks: AsyncIterator[bytes]) -> ObjectInfo:
        sha = hashlib.sha256()
        buffer = bytearray()
        async for chunk in chunks:
            sha.update(chunk)
            buffer.extend(chunk)
        self.objects[key] = bytes(buffer)
        return ObjectInfo(key=key, size=len(buffer), sha256=sha.hexdigest())

    async def read_stream(self, key: str) -> AsyncIterator[bytes]:
        data = self.objects.get(key)
        if data is None:
            raise NotFoundError(f"object not found: {key}")
        for start in range(0, len(data), CHUNK):
            yield data[start : start + CHUNK]

    async def delete_prefix(self, prefix: str) -> int:
        doomed = [k for k in self.objects if k.startswith(prefix)]
        for key in doomed:
            del self.objects[key]
        return len(doomed)
