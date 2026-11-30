import pytest

from neuronix.core.errors import InvalidRequestError
from neuronix.models.domain import (
    plan_parts,
    validate_engines,
    validate_model_name,
    validate_sha256,
    validate_version,
)


@pytest.mark.parametrize("name", ["llama-3.1-8b", "qwen3", "a", "bge_m3.v2"])
def test_valid_model_names(name: str) -> None:
    assert validate_model_name(name) == name


@pytest.mark.parametrize("name", ["", "Llama", "-x", ".x", "a b", "a/b", "x" * 129, "é"])
def test_invalid_model_names(name: str) -> None:
    with pytest.raises(InvalidRequestError):
        validate_model_name(name)


@pytest.mark.parametrize("v", ["1.0.0", "v2", "2024-01-01", "1.0.0+cu121", "r1_final"])
def test_valid_versions(v: str) -> None:
    assert validate_version(v) == v


@pytest.mark.parametrize("v", ["", ".1", "-1", "1 0", "a/b", "x" * 65])
def test_invalid_versions(v: str) -> None:
    with pytest.raises(InvalidRequestError):
        validate_version(v)


def test_sha256_normalisation_and_rejection() -> None:
    assert validate_sha256(None) is None
    assert validate_sha256("A" * 64) == "a" * 64
    for bad in ("a" * 63, "g" * 64, ""):
        with pytest.raises(InvalidRequestError):
            validate_sha256(bad)


@pytest.mark.parametrize(
    ("size", "part", "expected"),
    [
        (0, 10, ("single", 1)),
        (10, 10, ("single", 1)),
        (11, 10, ("multipart", 2)),
        (100, 10, ("multipart", 10)),
    ],
)
def test_plan_parts(size: int, part: int, expected: tuple[str, int]) -> None:
    assert plan_parts(size, part) == expected


def test_plan_parts_limits() -> None:
    with pytest.raises(InvalidRequestError):
        plan_parts(-1, 10)
    with pytest.raises(InvalidRequestError):
        plan_parts(10 * 10_001, 10)  # more than 10,000 parts


def test_engines_are_validated_and_deduplicated() -> None:
    assert validate_engines(["vllm", "mock", "vllm"]) == ("vllm", "mock")
    with pytest.raises(InvalidRequestError, match="nope"):
        validate_engines(["vllm", "nope"])
