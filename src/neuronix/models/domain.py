"""Pure model-management domain."""

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from neuronix.core.errors import InvalidRequestError

KNOWN_ENGINES = frozenset({"vllm", "sglang", "triton", "mock"})
MAX_FILES_PER_VERSION = 10_000
MAX_PARTS = 10_000  # S3 limit

_MODEL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class Task(StrEnum):
    CHAT = "chat"
    COMPLETION = "completion"
    EMBEDDING = "embedding"
    VISION_CHAT = "vision-chat"


class VersionStatus(StrEnum):
    REGISTERING = "registering"
    READY = "ready"
    FAILED = "failed"
    ARCHIVED = "archived"


class VersionSource(StrEnum):
    UPLOAD = "upload"
    HUB = "hub"
    MLFLOW = "mlflow"


class UploadStatus(StrEnum):
    OPEN = "open"
    COMPLETED = "completed"
    ABORTED = "aborted"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Model:
    id: str
    project_id: str
    name: str
    task: Task
    created_at: datetime
    architecture: str | None = None
    framework: str | None = None
    description: str | None = None
    archived_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ModelVersion:
    id: str
    model_id: str
    version: str
    status: VersionStatus
    source: VersionSource
    created_at: datetime
    source_ref: str | None = None
    artifact_uri: str | None = None
    artifact_digest: str | None = None
    size_bytes: int | None = None
    format: str | None = None
    quantization: str | None = None
    context_length: int | None = None
    required_gpu_memory_gib: float | None = None
    supported_engines: tuple[str, ...] = ()
    base_version_id: str | None = None
    adapter_type: str | None = None
    license: str | None = None
    registry_ref: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class ApprovalStatus(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class Approval:
    """A decision that a model version may (or may not) run in an environment."""

    version_id: str
    environment: str
    status: ApprovalStatus
    decided_by: str | None
    decided_at: datetime


_ENVIRONMENT = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def validate_environment(environment: str) -> str:
    if not _ENVIRONMENT.match(environment):
        raise InvalidRequestError(
            "environment must be lowercase letters, digits and '-' (max 63 chars)"
        )
    return environment


@dataclass(frozen=True, slots=True)
class FileSpec:
    path: str
    size: int
    sha256: str | None = None


@dataclass(frozen=True, slots=True)
class UploadFile:
    path: str
    key: str
    size: int
    mode: str  # "single" (one presigned PUT) | "multipart"
    part_count: int
    sha256: str | None = None
    upload_id: str | None = None  # the S3 multipart upload id, for mode == "multipart"


@dataclass(frozen=True, slots=True)
class UploadSession:
    id: str
    version_id: str
    status: UploadStatus
    files: tuple[UploadFile, ...]
    expires_at: datetime
    created_by: str | None = None


def validate_model_name(name: str) -> str:
    if not _MODEL_NAME.match(name):
        raise InvalidRequestError(
            "model name must be lowercase letters, digits, '.', '_' or '-' (max 128 chars)"
        )
    return name


def validate_version(version: str) -> str:
    if not _VERSION.match(version):
        raise InvalidRequestError(
            "version must start with a letter or digit and use letters, digits, '.', '_', '+', '-'"
        )
    return version


def validate_sha256(value: str | None) -> str | None:
    if value is None:
        return None
    lowered = value.lower()
    if not _SHA256.match(lowered):
        raise InvalidRequestError("sha256 must be 64 hexadecimal characters")
    return lowered


def plan_parts(size: int, part_size: int) -> tuple[str, int]:
    """How a file of ``size`` bytes is uploaded: one presigned PUT, or N multipart parts."""
    if size < 0:
        raise InvalidRequestError("file size must not be negative")
    if size <= part_size:
        return "single", 1
    count = math.ceil(size / part_size)
    if count > MAX_PARTS:
        raise InvalidRequestError("file too large for the configured part size")
    return "multipart", count


def validate_engines(engines: list[str]) -> tuple[str, ...]:
    unknown = sorted(set(engines) - KNOWN_ENGINES)
    if unknown:
        raise InvalidRequestError(f"unknown engine(s): {', '.join(unknown)}")
    return tuple(dict.fromkeys(engines))
