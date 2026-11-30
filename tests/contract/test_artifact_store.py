"""One contract suite for every ArtifactStore implementation (memory here, S3 against RustFS).

The ``s3`` variant needs Docker and is marked ``integration``; ``make test`` skips it.
"""

import hashlib
import os
from collections.abc import AsyncIterator, Iterator

import pytest
from tests.fakes.artifact_clients import PresignedClient

from neuronix.core.errors import NotFoundError
from neuronix.registry.domain import CompletedPart
from neuronix.registry.ports import ArtifactStore

MIB = 1024 * 1024


@pytest.fixture(params=["memory", pytest.param("s3", marks=pytest.mark.integration)])
def backend(request: pytest.FixtureRequest) -> Iterator[tuple[ArtifactStore, PresignedClient]]:
    if request.param == "memory":
        from tests.fakes.artifact_clients import MemoryClient

        from neuronix.registry.adapters.memory import InMemoryArtifactStore

        store = InMemoryArtifactStore(enforce_min_part_size=True)
        yield store, MemoryClient(store)
        return
    s3_store: ArtifactStore = request.getfixturevalue("s3_store")
    yield s3_store, request.getfixturevalue("s3_http_client")


async def chunks(data: bytes, size: int = 700_000) -> AsyncIterator[bytes]:
    for i in range(0, len(data), size):
        yield data[i : i + size]


async def test_single_put_upload_round_trip(backend: tuple[ArtifactStore, PresignedClient]) -> None:
    store, client = backend
    key = f"contract/{os.urandom(4).hex()}/config.json"
    client.put(store.presign_put(key, 600), b'{"a": 1}')
    info = await store.stat(key)
    assert info is not None
    assert info.size == 8
    assert store.uri(key).endswith("/" + key)


async def test_multipart_upload_round_trip(backend: tuple[ArtifactStore, PresignedClient]) -> None:
    store, client = backend
    key = f"contract/{os.urandom(4).hex()}/weights.bin"
    payload = [os.urandom(5 * MIB), os.urandom(5 * MIB), os.urandom(123_457)]
    upload_id = await store.init_multipart(key)
    parts = []
    for number, data in enumerate(payload, start=1):
        etag = client.put(store.presign_part(key, upload_id, number, 600), data)
        parts.append(CompletedPart(number, etag))
    await store.complete_multipart(key, upload_id, parts)

    info = await store.stat(key)
    assert info is not None
    assert info.size == sum(len(p) for p in payload)
    read = hashlib.sha256()
    async for chunk in store.read_stream(key):
        read.update(chunk)
    assert read.hexdigest() == hashlib.sha256(b"".join(payload)).hexdigest()


async def test_abort_is_idempotent_and_leaves_no_object(
    backend: tuple[ArtifactStore, PresignedClient],
) -> None:
    store, _ = backend
    key = f"contract/{os.urandom(4).hex()}/abort.bin"
    upload_id = await store.init_multipart(key)
    await store.abort_multipart(key, upload_id)
    await store.abort_multipart(key, upload_id)  # second abort: no error
    assert await store.stat(key) is None


async def test_stat_of_a_missing_object_is_none_and_read_raises(
    backend: tuple[ArtifactStore, PresignedClient],
) -> None:
    store, _ = backend
    key = f"contract/{os.urandom(4).hex()}/missing"
    assert await store.stat(key) is None
    with pytest.raises(NotFoundError):
        async for _ in store.read_stream(key):
            pass


async def test_put_stream_returns_size_and_sha256_and_lists_and_deletes(
    backend: tuple[ArtifactStore, PresignedClient],
) -> None:
    store, _ = backend
    prefix = f"contract/{os.urandom(4).hex()}/"
    small, big = os.urandom(300_000), os.urandom(17 * MIB)  # big crosses the multipart threshold
    a = await store.put_stream(prefix + "small.bin", chunks(small))
    b = await store.put_stream(prefix + "nested/big.bin", chunks(big))
    assert (a.size, a.sha256) == (len(small), hashlib.sha256(small).hexdigest())
    assert (b.size, b.sha256) == (len(big), hashlib.sha256(big).hexdigest())

    listed = await store.list(prefix)
    assert [(o.key, o.size) for o in listed] == [
        (prefix + "nested/big.bin", len(big)),
        (prefix + "small.bin", len(small)),
    ]
    assert await store.delete_prefix(prefix) == 2
    assert await store.list(prefix) == []


async def test_empty_stream_creates_an_empty_object(
    backend: tuple[ArtifactStore, PresignedClient],
) -> None:
    store, _ = backend
    key = f"contract/{os.urandom(4).hex()}/empty"
    info = await store.put_stream(key, chunks(b""))
    assert info.size == 0
    assert info.sha256 == hashlib.sha256(b"").hexdigest()
