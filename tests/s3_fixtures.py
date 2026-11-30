"""Shared fixtures: a throwaway RustFS container (S3 API) for contract and integration tests.

Set ``NEURONIX_TEST_S3_ENDPOINT`` (plus ``..._KEY``/``..._SECRET``) to use an existing S3 server
instead of starting a container.
"""

import contextlib
import os
import time
from collections.abc import Iterator
from dataclasses import dataclass

import boto3
import httpx
import pytest
from botocore.config import Config
from testcontainers.core.container import DockerContainer

from neuronix.registry.adapters.s3 import S3ArtifactStore
from tests.fakes.artifact_clients import HttpClient, PresignedClient

RUSTFS_IMAGE = "rustfs/rustfs:1.0.7-glibc"
KEY, SECRET = "neuronix-test", "neuronix-test-secret"
BUCKET = "neuronix-test"


@dataclass(frozen=True)
class S3Endpoint:
    url: str
    public_url: str  # same server under another host name, like a client outside the network
    access_key: str
    secret_key: str
    bucket: str


def _wait_healthy(url: str) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{url}/health", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise RuntimeError("S3 test server did not become healthy")


def _make_bucket(url: str, key: str, secret: str, bucket: str) -> None:
    client = boto3.client(
        "s3",
        endpoint_url=url,
        aws_access_key_id=key,
        aws_secret_access_key=secret,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}),
    )
    with contextlib.suppress(client.exceptions.BucketAlreadyOwnedByYou):
        client.create_bucket(Bucket=bucket)


@pytest.fixture(scope="session")
def s3_endpoint() -> Iterator[S3Endpoint]:
    external = os.environ.get("NEURONIX_TEST_S3_ENDPOINT")
    if external:
        key = os.environ["NEURONIX_TEST_S3_KEY"]
        secret = os.environ["NEURONIX_TEST_S3_SECRET"]
        _make_bucket(external, key, secret, BUCKET)
        yield S3Endpoint(external, external, key, secret, BUCKET)
        return
    container = (
        DockerContainer(RUSTFS_IMAGE)
        .with_env("RUSTFS_ACCESS_KEY", KEY)
        .with_env("RUSTFS_SECRET_KEY", SECRET)
        .with_exposed_ports(9000)
    )
    with container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(9000)
        url = f"http://{host}:{port}"
        _wait_healthy(url)
        _make_bucket(url, KEY, SECRET, BUCKET)
        public = url.replace("//localhost:", "//127.0.0.1:")
        yield S3Endpoint(url, public, KEY, SECRET, BUCKET)


@pytest.fixture
def s3_store(s3_endpoint: S3Endpoint) -> S3ArtifactStore:
    return S3ArtifactStore(
        bucket=s3_endpoint.bucket,
        endpoint_url=s3_endpoint.url,
        public_endpoint_url=s3_endpoint.public_url,
        access_key=s3_endpoint.access_key,
        secret_key=s3_endpoint.secret_key,
    )


@pytest.fixture
def s3_http_client() -> PresignedClient:
    return HttpClient()
