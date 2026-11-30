"""S3-compatible ArtifactStore on boto3 (verified against RustFS; see docs/operations).

boto3 is synchronous, so every network call runs in a worker thread. Presigning is local
computation and is called directly. Presigned URLs are signed for ``public_endpoint_url``: a
signature binds the Host header, so a URL for the in-network endpoint is rejected (403) when a
client outside the network uses it.
"""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from neuronix.core.errors import NotFoundError
from neuronix.registry.domain import CompletedPart, ObjectInfo
from neuronix.registry.ports import RegistryError

_STREAM_PART = 16 * 1024 * 1024  # buffer size for put_stream multipart parts
_READ_CHUNK = 4 * 1024 * 1024


def _is_missing(exc: ClientError) -> bool:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    return code in {"404", "NoSuchKey", "NotFound", "NoSuchUpload"}


class S3ArtifactStore:
    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str,
        public_endpoint_url: str | None,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
    ) -> None:
        self._bucket = bucket
        cfg = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 3, "mode": "standard"},
        )

        def make(endpoint: str) -> Any:
            return boto3.client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
                config=cfg,
            )

        self._s3 = make(endpoint_url)
        self._signer = make(public_endpoint_url or endpoint_url)

    def uri(self, key: str) -> str:
        return f"s3://{self._bucket}/{key}"

    async def _call(self, fn: Any, /, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, **kwargs)
        except ClientError as exc:
            if _is_missing(exc):
                raise NotFoundError("object or upload not found") from exc
            raise RegistryError("object storage request failed") from exc
        except BotoCoreError as exc:
            raise RegistryError("object storage is unreachable") from exc

    async def init_multipart(self, key: str) -> str:
        out = await self._call(
            self._s3.create_multipart_upload,
            Bucket=self._bucket,
            Key=key,
            ContentType="application/octet-stream",
        )
        return str(out["UploadId"])

    def presign_part(self, key: str, upload_id: str, part_number: int, ttl_seconds: int) -> str:
        return str(
            self._signer.generate_presigned_url(
                "upload_part",
                Params={
                    "Bucket": self._bucket,
                    "Key": key,
                    "UploadId": upload_id,
                    "PartNumber": part_number,
                },
                ExpiresIn=ttl_seconds,
            )
        )

    def presign_put(self, key: str, ttl_seconds: int) -> str:
        return str(
            self._signer.generate_presigned_url(
                "put_object", Params={"Bucket": self._bucket, "Key": key}, ExpiresIn=ttl_seconds
            )
        )

    async def complete_multipart(
        self, key: str, upload_id: str, parts: Sequence[CompletedPart]
    ) -> None:
        ordered = sorted(parts, key=lambda p: p.part_number)
        await self._call(
            self._s3.complete_multipart_upload,
            Bucket=self._bucket,
            Key=key,
            UploadId=upload_id,
            MultipartUpload={
                "Parts": [{"PartNumber": p.part_number, "ETag": p.etag} for p in ordered]
            },
        )

    async def abort_multipart(self, key: str, upload_id: str) -> None:
        try:
            await self._call(
                self._s3.abort_multipart_upload, Bucket=self._bucket, Key=key, UploadId=upload_id
            )
        except NotFoundError:
            return  # already gone: abort is idempotent

    async def stat(self, key: str) -> ObjectInfo | None:
        try:
            head = await self._call(self._s3.head_object, Bucket=self._bucket, Key=key)
        except NotFoundError:
            return None
        return ObjectInfo(
            key=key, size=int(head["ContentLength"]), etag=str(head.get("ETag", "")).strip('"')
        )

    async def list(self, prefix: str) -> list[ObjectInfo]:
        def collect() -> list[ObjectInfo]:
            found: list[ObjectInfo] = []
            for page in self._s3.get_paginator("list_objects_v2").paginate(
                Bucket=self._bucket, Prefix=prefix
            ):
                found.extend(
                    ObjectInfo(key=o["Key"], size=int(o["Size"]), etag=o.get("ETag", "").strip('"'))
                    for o in page.get("Contents", [])
                )
            return found

        result: list[ObjectInfo] = await self._call(collect)
        return result

    async def put_stream(self, key: str, chunks: AsyncIterator[bytes]) -> ObjectInfo:
        sha = hashlib.sha256()
        total = 0
        buffer = bytearray()
        upload_id: str | None = None
        parts: list[CompletedPart] = []
        try:
            async for chunk in chunks:
                sha.update(chunk)
                total += len(chunk)
                buffer.extend(chunk)
                while len(buffer) >= _STREAM_PART:
                    upload_id = upload_id or await self.init_multipart(key)
                    parts.append(await self._upload_part(key, upload_id, len(parts) + 1, buffer))
                    del buffer[:_STREAM_PART]
            if upload_id is None:
                await self._call(
                    self._s3.put_object, Bucket=self._bucket, Key=key, Body=bytes(buffer)
                )
            else:
                if buffer:
                    parts.append(await self._upload_part(key, upload_id, len(parts) + 1, buffer))
                await self.complete_multipart(key, upload_id, parts)
        except BaseException:
            if upload_id is not None:
                await self.abort_multipart(key, upload_id)
            raise
        return ObjectInfo(key=key, size=total, sha256=sha.hexdigest())

    async def _upload_part(
        self, key: str, upload_id: str, number: int, buffer: bytearray
    ) -> CompletedPart:
        body = bytes(buffer[:_STREAM_PART])
        out = await self._call(
            self._s3.upload_part,
            Bucket=self._bucket,
            Key=key,
            UploadId=upload_id,
            PartNumber=number,
            Body=body,
        )
        return CompletedPart(part_number=number, etag=str(out["ETag"]))

    async def read_stream(self, key: str) -> AsyncIterator[bytes]:
        obj = await self._call(self._s3.get_object, Bucket=self._bucket, Key=key)
        iterator: Iterator[bytes] = obj["Body"].iter_chunks(chunk_size=_READ_CHUNK)
        try:
            while True:
                chunk = await asyncio.to_thread(next, iterator, None)
                if chunk is None:
                    return
                yield chunk
        finally:
            await asyncio.to_thread(obj["Body"].close)

    async def delete_prefix(self, prefix: str) -> int:
        objects = await self.list(prefix)
        for start in range(0, len(objects), 1000):
            batch = objects[start : start + 1000]
            await self._call(
                self._s3.delete_objects,
                Bucket=self._bucket,
                Delete={"Objects": [{"Key": o.key} for o in batch], "Quiet": True},
            )
        return len(objects)
