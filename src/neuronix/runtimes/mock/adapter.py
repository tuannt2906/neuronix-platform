"""The ``mock`` engine: an OpenAI-compatible fake for development, tests and failure drills."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from neuronix.runtimes.domain import (
    ModelInfo,
    PortSpec,
    ProbeSet,
    ProbeSpec,
    ResourceSpec,
    RuntimeCapabilities,
    ServingCheck,
    ValidationIssue,
    WorkloadRequest,
    WorkloadSpec,
)
from neuronix.runtimes.ports import ServingHttp
from neuronix.runtimes.serving import openai_models_check

PORT = 8000


class MockParams(BaseModel):
    """Behaviour knobs. ``startup_delay_s`` simulates LOADING; the rest inject failures."""

    model_config = ConfigDict(extra="forbid")

    ttft_ms: int = Field(default=20, ge=0, le=60_000)
    tpot_ms: int = Field(default=5, ge=0, le=10_000)
    output_tokens: int = Field(default=16, ge=1, le=4096)
    startup_delay_s: float = Field(default=0.0, ge=0, le=3600)
    fail_rate: float = Field(default=0.0, ge=0, le=1)
    fail_mode: Literal["500", "503", "hang", "disconnect_mid_stream"] = "500"
    crash_after_s: float | None = Field(default=None, ge=0)
    embedding_dim: int = Field(default=8, ge=1, le=4096)


class MockRuntimeAdapter:
    engine = "mock"
    params_model: type[BaseModel] = MockParams

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            tasks=frozenset({"chat", "completion", "embedding", "vision-chat"}),
            tensor_parallel=False,
        )

    def default_params(self) -> MockParams:
        return MockParams()

    def validate(
        self,
        model: ModelInfo,
        params: BaseModel,
        resources: ResourceSpec,
    ) -> list[ValidationIssue]:
        assert isinstance(params, MockParams)
        if resources.gpu_count > 1:
            return [
                ValidationIssue("gpus_per_replica", "the mock engine has no tensor parallelism")
            ]
        return []

    def build_workload(self, request: WorkloadRequest) -> WorkloadSpec:
        params = request.params
        assert isinstance(params, MockParams)
        env = (
            ("MOCK_SERVED_MODEL", request.served_name),
            ("MOCK_TTFT_MS", str(params.ttft_ms)),
            ("MOCK_TPOT_MS", str(params.tpot_ms)),
            ("MOCK_OUTPUT_TOKENS", str(params.output_tokens)),
            ("MOCK_STARTUP_DELAY_S", str(params.startup_delay_s)),
            ("MOCK_FAIL_RATE", str(params.fail_rate)),
            ("MOCK_FAIL_MODE", params.fail_mode),
            ("MOCK_EMBEDDING_DIM", str(params.embedding_dim)),
            ("MOCK_PORT", str(PORT)),
            *((("MOCK_CRASH_AFTER_S", str(params.crash_after_s)),) if params.crash_after_s else ()),
            ("NEURONIX__OBSERVABILITY__LOG_FORMAT", "json"),
        )
        period = 2
        return WorkloadSpec(
            name=request.slug,
            deployment_id=request.deployment_id,
            generation=request.generation,
            engine=self.engine,
            served_model_name=request.served_name,
            image=request.image,
            command=request.command,  # empty: the image entrypoint is the neuronix CLI
            args=("mock-runtime",),
            env=env,
            ports=(PortSpec("http", PORT),),
            resources=request.resources,
            model_source=None,
            probes=ProbeSet(
                startup=ProbeSpec(
                    "/health",
                    "http",
                    period_seconds=period,
                    failure_threshold=max(1, request.loading_timeout_seconds // period),
                ),
                readiness=ProbeSpec("/health", "http", period_seconds=period),
                liveness=ProbeSpec("/health", "http", period_seconds=10, failure_threshold=6),
            ),
            replicas=request.replicas,
            termination_grace_seconds=10,
            labels={"neuronix.io/engine": self.engine},
        )

    async def check_serving(
        self, http: ServingHttp, base_url: str, served_name: str
    ) -> ServingCheck:
        return await openai_models_check(http, base_url, served_name)

    def metric_mapping(self) -> dict[str, tuple[str, ...]]:
        return {
            "requests_running": ("vllm:num_requests_running",),
            "requests_waiting": ("vllm:num_requests_waiting",),
            "kv_cache_usage": ("vllm:gpu_cache_usage_perc",),
        }
