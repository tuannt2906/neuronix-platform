"""vLLM adapter.

Flags follow the documented ``vllm serve`` options (``--tensor-parallel-size``,
``--gpu-memory-utilization``, ``--max-model-len``, ``--port``) plus ``--served-model-name``.
Details that differ between vLLM releases (the image entrypoint, the embedding flag, metric names)
are configuration or constants covered by golden tests and are listed in
docs/operations/server-verification.md: verify them against the image you pin.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from neuronix.runtimes.domain import (
    ModelInfo,
    ModelSource,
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
DEFAULT_COMMAND = ("vllm", "serve")  # override per deployment through runtimes.vllm.command
MODEL_MOUNT = "/models"


class VllmParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_model_len: int | None = Field(default=None, ge=1)
    gpu_memory_utilization: float = Field(default=0.9, gt=0.1, le=0.99)
    dtype: Literal["auto", "half", "float16", "bfloat16", "float32"] | None = None
    quantization: str | None = None
    max_num_seqs: int | None = Field(default=None, ge=1)
    enable_prefix_caching: bool = False
    enable_lora: bool = False
    trust_remote_code: bool = False
    # Escape hatch for flags we do not model. The management API restricts it to platform admins.
    extra_args: list[str] = Field(default_factory=list)


class VllmRuntimeAdapter:
    engine = "vllm"
    params_model: type[BaseModel] = VllmParams

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            tasks=frozenset({"chat", "completion", "embedding", "vision-chat"}),
            lora=True,
            tensor_parallel=True,
        )

    def default_params(self) -> VllmParams:
        return VllmParams()

    def validate(
        self,
        model: ModelInfo,
        params: BaseModel,
        resources: ResourceSpec,
    ) -> list[ValidationIssue]:
        assert isinstance(params, VllmParams)
        issues: list[ValidationIssue] = []
        if resources.gpu_count < 1:
            issues.append(ValidationIssue("gpus_per_replica", "vLLM needs at least one GPU"))
        if model.adapter_type == "lora" and not params.enable_lora:
            issues.append(
                ValidationIssue("engine_params.enable_lora", "set enable_lora for adapters")
            )
        if (
            params.max_model_len
            and model.context_length
            and params.max_model_len > model.context_length
        ):
            issues.append(
                ValidationIssue(
                    "engine_params.max_model_len",
                    f"exceeds the model's context length ({model.context_length})",
                )
            )
        if model.artifact_uri is None:
            issues.append(ValidationIssue("model_version", "the version has no artifacts"))
        return issues

    def build_workload(self, request: WorkloadRequest) -> WorkloadSpec:
        p = request.params
        assert isinstance(p, VllmParams)
        model = request.model
        mount = f"{MODEL_MOUNT}/{model.version_id}"
        args: list[str] = [
            mount,
            "--served-model-name",
            request.served_name,
            "--host",
            "0.0.0.0",  # noqa: S104 - bound inside the pod/container network
            "--port",
            str(PORT),
            "--tensor-parallel-size",
            str(max(request.resources.gpu_count, 1)),
            "--gpu-memory-utilization",
            f"{p.gpu_memory_utilization:g}",
        ]
        if p.max_model_len:
            args += ["--max-model-len", str(p.max_model_len)]
        if p.dtype:
            args += ["--dtype", p.dtype]
        if p.quantization:
            args += ["--quantization", p.quantization]
        if p.max_num_seqs:
            args += ["--max-num-seqs", str(p.max_num_seqs)]
        if p.enable_prefix_caching:
            args.append("--enable-prefix-caching")
        if p.enable_lora:
            args.append("--enable-lora")
        if p.trust_remote_code:
            args.append("--trust-remote-code")
        if model.task == "embedding":
            args += ["--task", "embed"]  # flag name differs across releases: verify
        args += p.extra_args

        period = 10
        probe_port = "http"
        return WorkloadSpec(
            name=request.slug,
            deployment_id=request.deployment_id,
            generation=request.generation,
            engine=self.engine,
            served_model_name=request.served_name,
            image=request.image,
            command=request.command or DEFAULT_COMMAND,
            args=tuple(args),
            env=(("HF_HUB_OFFLINE", "1"),),  # weights come from the artifact store, never the hub
            ports=(PortSpec("http", PORT),),
            resources=request.resources
            if request.resources.shm_size
            else ResourceSpec(
                gpu_class=request.resources.gpu_class,
                gpu_count=request.resources.gpu_count,
                cpu=request.resources.cpu,
                memory=request.resources.memory,
                shm_size="16Gi",  # tensor parallel workers exchange data through shared memory
            ),
            model_source=ModelSource(
                version_id=model.version_id,
                artifact_uri=model.artifact_uri or "",
                mount_path=mount,
                digest=model.digest,
            ),
            probes=ProbeSet(
                # Big models load for minutes: the startup probe tolerates the loading timeout,
                # so liveness never kills a pod that is still reading weights.
                startup=ProbeSpec(
                    "/health",
                    probe_port,
                    period_seconds=period,
                    failure_threshold=max(1, request.loading_timeout_seconds // period),
                ),
                readiness=ProbeSpec("/health", probe_port, period_seconds=period),
                liveness=ProbeSpec("/health", probe_port, period_seconds=30, failure_threshold=4),
            ),
            replicas=request.replicas,
            termination_grace_seconds=120,
            labels={"neuronix.io/engine": self.engine},
        )

    async def check_serving(
        self, http: ServingHttp, base_url: str, served_name: str
    ) -> ServingCheck:
        # /health only tells us the engine process is alive; /v1/models listing the served name
        # is the "model loaded" signal.
        return await openai_models_check(http, base_url, served_name)

    def metric_mapping(self) -> dict[str, tuple[str, ...]]:
        return {
            "requests_running": ("vllm:num_requests_running",),
            "requests_waiting": ("vllm:num_requests_waiting",),
            "kv_cache_usage": ("vllm:gpu_cache_usage_perc", "vllm:kv_cache_usage_perc"),
            "prompt_tokens": ("vllm:prompt_tokens_total",),
            "generation_tokens": ("vllm:generation_tokens_total",),
            "ttft_seconds": ("vllm:time_to_first_token_seconds",),
            "tpot_seconds": (
                "vllm:time_per_output_token_seconds",
                "vllm:inter_token_latency_seconds",
            ),
        }
