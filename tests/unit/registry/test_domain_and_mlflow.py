import httpx
import pytest
import respx

from neuronix.core.errors import InvalidRequestError
from neuronix.registry.adapters.mlflow import MlflowRegistryBackend
from neuronix.registry.adapters.null import NullRegistryBackend
from neuronix.registry.domain import (
    RegistrationInfo,
    artifact_key,
    artifact_prefix,
    manifest_digest,
    validate_relative_path,
)
from neuronix.registry.ports import RegistryError


def test_key_layout() -> None:
    assert artifact_prefix("acme", "llama", "1.0.0") == "models/acme/llama/1.0.0/"
    assert (
        artifact_key("acme", "llama", "1.0.0", "tokenizer/vocab.json")
        == "models/acme/llama/1.0.0/tokenizer/vocab.json"
    )


@pytest.mark.parametrize(
    "path",
    ["", "/abs", "a//b", "../x", "a/../b", "a/./b", "a\\b", "x" * 1025, "bad\nname", "a/ ", ".."],
)
def test_unsafe_paths_are_rejected(path: str) -> None:
    with pytest.raises(InvalidRequestError):
        validate_relative_path(path)


@pytest.mark.parametrize(
    "path",
    ["config.json", "model-00001-of-00004.safetensors", "sub/dir/file_1.bin", ".gitattributes"],
)
def test_normal_paths_are_accepted(path: str) -> None:
    assert validate_relative_path(path) == path


def test_manifest_digest_is_order_independent_and_content_sensitive() -> None:
    a = [("a", 1, "x" * 64), ("b", 2, None)]
    assert manifest_digest(a) == manifest_digest(reversed(a))
    assert manifest_digest(a) != manifest_digest([("a", 1, "x" * 64), ("b", 3, None)])
    assert manifest_digest(a).startswith("sha256:")


INFO = RegistrationInfo("acme", "llama", "1.0.0", "s3://b/models/acme/llama/1.0.0/", {"k": "v"})


async def test_null_backend_does_nothing() -> None:
    assert await NullRegistryBackend().on_version_registered(INFO) is None


@respx.mock
async def test_mlflow_registers_model_then_version() -> None:
    create_model = respx.post("http://mlflow.test/api/2.0/mlflow/registered-models/create").respond(
        200, json={}
    )
    create_version = respx.post("http://mlflow.test/api/2.0/mlflow/model-versions/create").respond(
        200, json={"model_version": {"name": "acme.llama", "version": "7"}}
    )
    backend = MlflowRegistryBackend(tracking_uri="http://mlflow.test", token="tok")
    ref = await backend.on_version_registered(INFO)
    assert ref == {"backend": "mlflow", "name": "acme.llama", "version": "7"}
    assert create_model.called
    body = create_version.calls[0].request.read().decode()
    assert '"source":"s3://b/models/acme/llama/1.0.0/"' in body.replace(" ", "")
    assert create_version.calls[0].request.headers["authorization"] == "Bearer tok"
    await backend.aclose()


@respx.mock
async def test_mlflow_existing_model_is_not_an_error() -> None:
    respx.post("http://mlflow.test/api/2.0/mlflow/registered-models/create").respond(
        400, json={"error_code": "RESOURCE_ALREADY_EXISTS"}
    )
    respx.post("http://mlflow.test/api/2.0/mlflow/model-versions/create").respond(
        200, json={"model_version": {"version": "2"}}
    )
    backend = MlflowRegistryBackend(tracking_uri="http://mlflow.test")
    assert (await backend.on_version_registered(INFO))["version"] == "2"  # type: ignore[index]


@respx.mock
@pytest.mark.parametrize("status", [500, 503, 401])
async def test_mlflow_failures_surface_as_registry_error_so_the_job_retries(status: int) -> None:
    respx.post("http://mlflow.test/api/2.0/mlflow/registered-models/create").respond(status)
    backend = MlflowRegistryBackend(tracking_uri="http://mlflow.test")
    with pytest.raises(RegistryError):
        await backend.on_version_registered(INFO)


@respx.mock
async def test_mlflow_unreachable_is_a_registry_error() -> None:
    respx.post("http://mlflow.test/api/2.0/mlflow/registered-models/create").mock(
        side_effect=httpx.ConnectError("boom")
    )
    with pytest.raises(RegistryError):
        await MlflowRegistryBackend(tracking_uri="http://mlflow.test").on_version_registered(INFO)
