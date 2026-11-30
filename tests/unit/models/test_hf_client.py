import httpx
import pytest
import respx

from neuronix.models.adapters.hf import DisabledHub, HuggingFaceHub
from neuronix.models.ports import HubError

BASE = "http://hub.test"


def hub(**kw) -> HuggingFaceHub:  # type: ignore[no-untyped-def]
    return HuggingFaceHub(endpoint_url=BASE, token=kw.pop("token", "hf_secret"), **kw)


@respx.mock
async def test_list_files_parses_files_lfs_oid_and_ignores_directories() -> None:
    route = respx.get(f"{BASE}/api/models/org/repo/tree/main").respond(
        200,
        json=[
            {"type": "directory", "path": "sub"},
            {"type": "file", "path": "config.json", "size": 12},
            {
                "type": "file",
                "path": "w.safetensors",
                "size": 134,
                "lfs": {"oid": "A" * 64, "size": 1000},
            },
            {"type": "file", "path": "w2.bin", "size": 5, "lfs": {"oid": "sha256:" + "b" * 64}},
        ],
    )
    files = await hub().list_files("org/repo", "main")
    assert [(f.path, f.size, f.sha256) for f in files] == [
        ("config.json", 12, None),
        ("w.safetensors", 1000, "a" * 64),  # the LFS size is the real content size
        ("w2.bin", 5, "b" * 64),
    ]
    request = route.calls[0].request
    assert request.url.params["recursive"] == "true"
    assert request.headers["authorization"] == "Bearer hf_secret"


@respx.mock
async def test_listing_follows_link_header_pagination_and_encodes_revisions() -> None:
    respx.get(f"{BASE}/api/models/org/repo/tree/refs%2Fpr%2F1").respond(
        200,
        json=[{"type": "file", "path": "a", "size": 1}],
        headers={"Link": f'<{BASE}/page2>; rel="next"'},
    )
    respx.get(f"{BASE}/page2").respond(200, json=[{"type": "file", "path": "b", "size": 2}])
    files = await hub().list_files("org/repo", "refs/pr/1")
    assert [f.path for f in files] == ["a", "b"]


@respx.mock
@pytest.mark.parametrize(
    ("status", "retryable"),
    [(401, False), (403, False), (404, False), (429, True), (500, True), (503, True)],
)
async def test_listing_error_classification(status: int, retryable: bool) -> None:
    respx.get(f"{BASE}/api/models/org/repo/tree/main").respond(status)
    with pytest.raises(HubError) as info:
        await hub().list_files("org/repo", "main")
    assert info.value.retryable is retryable
    assert "hf_secret" not in str(info.value)


@respx.mock
async def test_network_errors_and_garbage_responses() -> None:
    respx.get(f"{BASE}/api/models/org/repo/tree/main").mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(HubError) as info:
        await hub().list_files("org/repo", "main")
    assert info.value.retryable
    respx.get(f"{BASE}/api/models/org/bad/tree/main").respond(200, json={"not": "a list"})
    with pytest.raises(HubError) as bad:
        await hub().list_files("org/bad", "main")
    assert not bad.value.retryable


@respx.mock
async def test_open_file_streams_content_and_classifies_errors() -> None:
    respx.get(f"{BASE}/org/repo/resolve/main/dir/file%20name.bin").respond(
        200, content=b"x" * 3_000_000
    )
    got = b"".join([c async for c in hub().open_file("org/repo", "main", "dir/file name.bin")])
    assert len(got) == 3_000_000

    respx.get(f"{BASE}/org/repo/resolve/main/missing").respond(404)
    with pytest.raises(HubError) as info:
        _ = [c async for c in hub().open_file("org/repo", "main", "missing")]
    assert not info.value.retryable


async def test_disabled_hub_fails_permanently_and_clearly() -> None:
    with pytest.raises(HubError, match="not configured") as info:
        await DisabledHub().list_files("a/b", "main")
    assert not info.value.retryable
    with pytest.raises(HubError, match="not configured"):
        _ = [c async for c in DisabledHub().open_file("a/b", "main", "x")]
