"""Pure registry domain: object keys, path safety, manifest digest, value objects."""

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from neuronix.core.errors import InvalidRequestError

_SEGMENT = re.compile(r"^[A-Za-z0-9._+-][A-Za-z0-9._+ -]{0,254}$")
MAX_PATH_LENGTH = 1024


@dataclass(frozen=True, slots=True)
class ObjectInfo:
    key: str
    size: int
    etag: str | None = None
    sha256: str | None = None  # only known when this process streamed the content


@dataclass(frozen=True, slots=True)
class CompletedPart:
    part_number: int
    etag: str


@dataclass(frozen=True, slots=True)
class RegistrationInfo:
    """What the registry mirror needs to know about a ready model version."""

    project_slug: str
    model_name: str
    version: str
    artifact_uri: str
    tags: dict[str, str] = field(default_factory=dict)


def validate_relative_path(path: str) -> str:
    """Reject anything that could escape a version's prefix or confuse S3 listings."""
    if not path or len(path) > MAX_PATH_LENGTH or path.startswith("/") or "\\" in path:
        raise InvalidRequestError(f"invalid file path: {path!r}")
    for segment in path.split("/"):
        if segment in ("", ".", "..") or not _SEGMENT.match(segment):
            raise InvalidRequestError(f"invalid file path: {path!r}")
    return path


def artifact_prefix(project_slug: str, model_name: str, version: str) -> str:
    return f"models/{project_slug}/{model_name}/{version}/"


def artifact_key(project_slug: str, model_name: str, version: str, relative_path: str) -> str:
    return artifact_prefix(project_slug, model_name, version) + validate_relative_path(
        relative_path
    )


def manifest_digest(files: Iterable[tuple[str, int, str | None]]) -> str:
    """Stable digest of a version's file list: ``path``, ``size`` and ``sha256`` (or ``-``).

    Identifies the artifact content set without hashing hundreds of gigabytes in the API process.
    """
    lines = sorted(f"{path}\t{size}\t{sha or '-'}" for path, size, sha in files)
    return "sha256:" + hashlib.sha256("\n".join(lines).encode()).hexdigest()
