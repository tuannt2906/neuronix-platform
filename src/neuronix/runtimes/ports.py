"""Ports of the runtimes module."""

from typing import Protocol

from pydantic import BaseModel

from neuronix.runtimes.domain import (
    HttpResult,
    ModelInfo,
    ResourceSpec,
    RuntimeCapabilities,
    ServingCheck,
    ValidationIssue,
    WorkloadRequest,
    WorkloadSpec,
)


class ServingHttp(Protocol):
    """Minimal HTTP access for readiness checks (kept tiny so adapters stay testable)."""

    async def get(self, url: str, *, timeout_seconds: float = 5.0) -> HttpResult: ...


class RuntimeAdapter(Protocol):
    engine: str
    params_model: type[BaseModel]

    def capabilities(self) -> RuntimeCapabilities: ...

    def default_params(self) -> BaseModel: ...

    def validate(
        self, model: ModelInfo, params: BaseModel, resources: ResourceSpec
    ) -> list[ValidationIssue]:
        """Engine-specific checks that need no cluster (task support, tensor parallel size...)."""
        ...

    def build_workload(self, request: WorkloadRequest) -> WorkloadSpec: ...

    async def check_serving(
        self, http: ServingHttp, base_url: str, served_name: str
    ) -> ServingCheck:
        """Has the model loaded and does the engine list it? (running is not ready)"""
        ...

    def metric_mapping(self) -> dict[str, tuple[str, ...]]:
        """Canonical metric name -> the engine's metric names, in order of preference."""
        ...
