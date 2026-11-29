from pathlib import Path

import pytest

from neuronix.config.secrets import (
    EnvFileSecretProvider,
    SecretResolutionError,
    parse_secret_ref,
)


def test_parse_each_scheme() -> None:
    assert parse_secret_ref("env://DB_URL").location == "DB_URL"
    assert parse_secret_ref("file:///run/secrets/x").location == "/run/secrets/x"
    k8s = parse_secret_ref("k8s-secret://ns/name#key")
    assert (k8s.location, k8s.key) == ("ns/name", "key")


@pytest.mark.parametrize(
    "bad",
    [
        "plain-value",
        "env://",
        "env://1BAD",
        "env://has space",
        "file://relative/path",
        "k8s-secret://ns#key",
        "k8s-secret://ns/name",
        "vault://x/y",
    ],
)
def test_parse_rejects_malformed(bad: str) -> None:
    with pytest.raises(SecretResolutionError):
        parse_secret_ref(bad)


async def test_resolve_env() -> None:
    provider = EnvFileSecretProvider({"TOKEN": "s3cr3t"})
    assert (await provider.resolve("env://TOKEN")).get_secret_value() == "s3cr3t"


async def test_resolve_env_missing_does_not_leak_ref_value() -> None:
    with pytest.raises(SecretResolutionError, match="NOPE"):
        await EnvFileSecretProvider({}).resolve("env://NOPE")


async def test_resolve_file_strips_one_trailing_newline(tmp_path: Path) -> None:
    f = tmp_path / "secret"
    f.write_text("value\n", encoding="utf-8")
    secret = await EnvFileSecretProvider({}).resolve(f"file://{f.as_posix()}")
    assert secret.get_secret_value() == "value"
    assert "value" not in repr(secret)  # SecretStr masks itself


async def test_resolve_missing_file(tmp_path: Path) -> None:
    with pytest.raises(SecretResolutionError, match="Cannot read"):
        await EnvFileSecretProvider({}).resolve(f"file://{(tmp_path / 'absent').as_posix()}")


async def test_k8s_scheme_unsupported_here() -> None:
    with pytest.raises(SecretResolutionError, match="not supported"):
        await EnvFileSecretProvider({}).resolve("k8s-secret://ns/name#key")
