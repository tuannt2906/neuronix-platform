"""Secret references (ADR-0010).

Configuration and the database never hold secret *values*, only references:

* ``env://NAME``                       value of an environment variable
* ``file:///absolute/path``            content of a mounted file (trailing newline stripped)
* ``k8s-secret://namespace/name#key``  a Kubernetes Secret key (resolved by a provider that has
                                       cluster access; not available in this provider)
"""

import asyncio
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Protocol

from pydantic import SecretStr, StringConstraints

from neuronix.core.errors import ConfigurationError

SecretRef = Annotated[str, StringConstraints(pattern=r"^(env|file|k8s-secret)://\S+$")]

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SecretResolutionError(ConfigurationError):
    code = "secret_resolution_failed"


@dataclass(frozen=True, slots=True)
class ParsedSecretRef:
    scheme: str
    location: str
    key: str | None = None


def parse_secret_ref(ref: str) -> ParsedSecretRef:
    scheme, sep, rest = ref.partition("://")
    if not sep or not rest:
        raise SecretResolutionError("Malformed secret reference")  # never echo the value
    if scheme == "env":
        if not _ENV_NAME.match(rest):
            raise SecretResolutionError("env:// reference needs a valid variable name")
        return ParsedSecretRef("env", rest)
    if scheme == "file":
        if not rest.startswith("/"):
            raise SecretResolutionError("file:// reference needs an absolute path (file:///path)")
        return ParsedSecretRef("file", rest)
    if scheme == "k8s-secret":
        location, _, key = rest.partition("#")
        if location.count("/") != 1 or not all(location.split("/")) or not key:
            raise SecretResolutionError("k8s-secret:// reference must be namespace/name#key")
        return ParsedSecretRef("k8s-secret", location, key)
    raise SecretResolutionError(f"Unsupported secret scheme: {scheme!r}")


class SecretProvider(Protocol):
    async def resolve(self, ref: str) -> SecretStr: ...


class EnvFileSecretProvider:
    """Resolves ``env://`` and ``file://`` references."""

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self._environ = os.environ if environ is None else environ

    async def resolve(self, ref: str) -> SecretStr:
        parsed = parse_secret_ref(ref)
        if parsed.scheme == "env":
            value = self._environ.get(parsed.location)
            if value is None:
                raise SecretResolutionError(f"Environment variable {parsed.location} is not set")
            return SecretStr(value)
        if parsed.scheme == "file":
            try:
                text = await asyncio.to_thread(Path(parsed.location).read_text, encoding="utf-8")
            except OSError as exc:
                raise SecretResolutionError(f"Cannot read secret file {parsed.location}") from exc
            return SecretStr(text.removesuffix("\n"))
        raise SecretResolutionError(
            f"The {parsed.scheme}:// scheme is not supported by this provider"
        )
