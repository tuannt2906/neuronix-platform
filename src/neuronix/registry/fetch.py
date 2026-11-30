"""Download a model version's artifacts from S3 to a local directory (``neuronix model-fetch``).

Runs as the init container / fetcher job next to an engine. A marker file records the artifact
digest, so a node that already holds the right weights skips the download (ADR-0011).
"""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import boto3
from botocore.config import Config

from neuronix.core.errors import InvalidRequestError, NotFoundError

MARKER = ".neuronix-complete"
_WORKERS = 8


def parse_s3_uri(uri: str) -> tuple[str, str]:
    parsed = urlparse(uri)
    if parsed.scheme != "s3" or not parsed.netloc:
        raise InvalidRequestError(f"not an s3:// URI: {uri!r}")
    return parsed.netloc, parsed.path.lstrip("/")


def _keys(client: Any, bucket: str, prefix: str) -> Iterator[tuple[str, int]]:
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            if not obj["Key"].endswith("/"):
                yield obj["Key"], int(obj["Size"])


def fetch_model(
    uri: str,
    dest: Path,
    *,
    endpoint_url: str,
    access_key: str,
    secret_key: str,
    region: str = "us-east-1",
    digest: str | None = None,
) -> int:
    """Return the number of files downloaded (0 when the marker already matches ``digest``)."""
    bucket, prefix = parse_s3_uri(uri)
    if not prefix.endswith("/"):
        prefix += "/"
    marker = dest / MARKER
    if digest and marker.is_file() and marker.read_text(encoding="utf-8").strip() == digest:
        return 0
    client = boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(
            s3={"addressing_style": "path"}, retries={"max_attempts": 5, "mode": "standard"}
        ),
    )
    objects = list(_keys(client, bucket, prefix))
    if not objects:
        raise NotFoundError(f"no artifacts under {uri}")
    dest.mkdir(parents=True, exist_ok=True)

    def download(item: tuple[str, int]) -> None:
        key, size = item
        target = dest / key[len(prefix) :]
        target = target.resolve()
        if dest.resolve() not in target.parents:  # a key can never escape the destination
            raise InvalidRequestError(f"unsafe object key: {key!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        client.download_file(bucket, key, str(partial))
        if partial.stat().st_size != size:
            raise OSError(f"short download for {key}")
        os.replace(partial, target)

    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        list(pool.map(download, objects))  # re-raises the first failure
    marker.write_text((digest or "unknown") + "\n", encoding="utf-8")
    return len(objects)
