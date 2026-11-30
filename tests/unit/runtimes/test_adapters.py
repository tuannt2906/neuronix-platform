"""Runtime adapters: golden workload specs, validation, serving checks, registry."""

import pytest

from neuronix.core.errors import InvalidRequestError
from neuronix.runtimes.domain import (
    HttpResult,
    ImageRef,
    ModelInfo,
    ResourceSpec,
    WorkloadRequest,
)
from neuronix.runtimes.mock.adapter import MockParams, MockRuntimeAdapter
from neuronix.runtimes.registry import RuntimeRegistry
from neuronix.runtimes.vllm.adapter import VllmParams, VllmRuntimeAdapter


def model(**kw) -> ModelInfo:  # type: ignore[no-untyped-def]
    base = {
        "version_id": "ver_1",
        "task": "chat",
        "artifact_uri": "s3://b/models/acme/llama/1/",
        "digest": "sha256:abc",
        "context_length": 8192,
    }
    return ModelInfo(**{**base, **kw})


def request(params, resources: ResourceSpec, **kw) -> WorkloadRequest:  # type: ignore[no-untyped-def]
    return WorkloadRequest(
        deployment_id="dep_1",
        slug="llama-prod",
        generation=3,
        served_name="llama-3",
        replicas=2,
        resources=resources,
        params=params,
        model=kw.pop("model_info", model()),
        image=kw.pop("image", ImageRef("vllm/vllm-openai", "v-pinned")),
        **kw,
    )


# ---------------------------------------------------------------------- vLLM
def test_vllm_workload_golden() -> None:
    spec = VllmRuntimeAdapter().build_workload(
        request(
            VllmParams(max_model_len=4096, dtype="bfloat16", enable_prefix_caching=True),
            ResourceSpec(gpu_class="a100-80g", gpu_count=4),
            loading_timeout_seconds=1800,
        )
    )
    assert spec.command == ("vllm", "serve")
    assert spec.args == (
        "/models/ver_1",
        "--served-model-name",
        "llama-3",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--tensor-parallel-size",
        "4",
        "--gpu-memory-utilization",
        "0.9",
        "--max-model-len",
        "4096",
        "--dtype",
        "bfloat16",
        "--enable-prefix-caching",
    )
    assert spec.env == (("HF_HUB_OFFLINE", "1"),)
    assert spec.model_source is not None
    assert (spec.model_source.artifact_uri, spec.model_source.mount_path) == (
        "s3://b/models/acme/llama/1/",
        "/models/ver_1",
    )
    assert spec.resources.shm_size == "16Gi"  # tensor parallel needs shared memory
    assert (
        spec.probes.startup.failure_threshold == 180
    )  # 1800 s / 10 s: liveness never kills a loading pod
    assert (spec.probes.readiness.path, spec.probes.liveness.path) == ("/health", "/health")
    assert (spec.name, spec.replicas, spec.generation, spec.http_port) == ("llama-prod", 2, 3, 8000)


def test_vllm_embedding_lora_and_extra_args() -> None:
    adapter = VllmRuntimeAdapter()
    spec = adapter.build_workload(
        request(
            VllmParams(
                enable_lora=True,
                trust_remote_code=True,
                quantization="awq",
                max_num_seqs=64,
                extra_args=["--foo", "1"],
            ),
            ResourceSpec(gpu_class="g", gpu_count=1),
            model_info=model(task="embedding"),
            command=("python3", "-m", "vllm.entrypoints.openai.api_server"),
        )
    )
    assert spec.command == (
        "python3",
        "-m",
        "vllm.entrypoints.openai.api_server",
    )  # overridable per image
    assert spec.args[-10:] == (
        "--quantization",
        "awq",
        "--max-num-seqs",
        "64",
        "--enable-lora",
        "--trust-remote-code",
        "--task",
        "embed",
        "--foo",
        "1",
    )


def test_vllm_validation() -> None:
    a = VllmRuntimeAdapter()
    gpu = ResourceSpec(gpu_class="g", gpu_count=1)
    assert a.validate(model(), VllmParams(), gpu) == []
    fields = lambda issues: {i.field for i in issues}  # noqa: E731
    assert "gpus_per_replica" in fields(
        a.validate(model(), VllmParams(), ResourceSpec(gpu_count=0))
    )
    assert "engine_params.max_model_len" in fields(
        a.validate(model(), VllmParams(max_model_len=100000), gpu)
    )
    assert "engine_params.enable_lora" in fields(
        a.validate(model(adapter_type="lora"), VllmParams(), gpu)
    )
    assert "model_version" in fields(a.validate(model(artifact_uri=None), VllmParams(), gpu))


def test_vllm_params_are_strict() -> None:
    with pytest.raises(ValueError, match="gpu_memory_utilization"):
        VllmParams(gpu_memory_utilization=1.5)
    with pytest.raises(ValueError, match="unknown_flag"):
        VllmParams.model_validate({"max_model_len": 10, "unknown_flag": True})


def test_vllm_capabilities_and_metrics_have_fallback_names() -> None:
    a = VllmRuntimeAdapter()
    assert a.capabilities().tensor_parallel
    assert a.capabilities().lora
    assert a.metric_mapping()["kv_cache_usage"] == (
        "vllm:gpu_cache_usage_perc",
        "vllm:kv_cache_usage_perc",
    )


# ---------------------------------------------------------------------- mock
def test_mock_workload_uses_the_image_entrypoint_and_carries_behaviour_in_env() -> None:
    spec = MockRuntimeAdapter().build_workload(
        request(
            MockParams(startup_delay_s=7.5, fail_rate=0.25, fail_mode="503", crash_after_s=30),
            ResourceSpec(),
            image=ImageRef("neuronix", "dev"),
        )
    )
    assert spec.command == ()
    assert spec.args == ("mock-runtime",)
    env = dict(spec.env)
    assert env["MOCK_SERVED_MODEL"] == "llama-3"
    assert (env["MOCK_STARTUP_DELAY_S"], env["MOCK_FAIL_RATE"], env["MOCK_FAIL_MODE"]) == (
        "7.5",
        "0.25",
        "503",
    )
    assert env["MOCK_CRASH_AFTER_S"] == "30.0"
    assert spec.model_source is None


def test_mock_rejects_tensor_parallel_and_unknown_params() -> None:
    a = MockRuntimeAdapter()
    assert (
        a.validate(model(), MockParams(), ResourceSpec(gpu_count=2))[0].field == "gpus_per_replica"
    )
    assert a.validate(model(), MockParams(), ResourceSpec()) == []
    with pytest.raises(ValueError, match="nope"):
        MockParams.model_validate({"nope": 1})


# --------------------------------------------------------------- serving check
class FakeHttp:
    def __init__(self, result: HttpResult | Exception) -> None:
        self.result = result
        self.urls: list[str] = []

    async def get(self, url: str, *, timeout_seconds: float = 5.0) -> HttpResult:
        self.urls.append(url)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.mark.parametrize(
    "adapter", [MockRuntimeAdapter(), VllmRuntimeAdapter()], ids=["mock", "vllm"]
)
async def test_serving_requires_the_model_to_be_listed(adapter) -> None:  # type: ignore[no-untyped-def]
    ok = FakeHttp(HttpResult(200, {"data": [{"id": "llama-3"}]}))
    assert (await adapter.check_serving(ok, "http://e:8000/", "llama-3")).ok
    assert ok.urls == ["http://e:8000/v1/models"]
    assert (
        "not listed"
        in (
            await adapter.check_serving(
                FakeHttp(HttpResult(200, {"data": [{"id": "other"}]})), "http://e", "llama-3"
            )
        ).detail
    )
    assert not (
        await adapter.check_serving(FakeHttp(HttpResult(503, None)), "http://e", "llama-3")
    ).ok
    assert not (
        await adapter.check_serving(FakeHttp(HttpResult(200, "garbage")), "http://e", "llama-3")
    ).ok
    down = await adapter.check_serving(FakeHttp(ConnectionError("refused")), "http://e", "llama-3")
    assert (down.ok, down.detail) == (False, "unreachable: ConnectionError")


# ------------------------------------------------------------ registry/images
def test_registry_resolves_engines_and_explains_unknown_ones() -> None:
    registry = RuntimeRegistry()
    assert registry.get("vllm").engine == "vllm"
    assert [a.engine for a in registry.engines()] == ["mock", "vllm"]
    with pytest.raises(InvalidRequestError, match="available: mock, vllm"):
        registry.get("tgi")


@pytest.mark.parametrize(
    ("repo", "mirror", "expected"),
    [
        ("vllm/vllm-openai", None, "vllm/vllm-openai:t"),
        ("vllm/vllm-openai", "reg.internal:5000", "reg.internal:5000/vllm/vllm-openai:t"),
        ("ghcr.io/acme/neuronix", "reg.internal:5000/", "reg.internal:5000/acme/neuronix:t"),
        ("neuronix", "reg.internal", "reg.internal/neuronix:t"),
        ("localhost/x/y", "m", "m/x/y:t"),
    ],
)
def test_image_rendering_with_a_registry_mirror(
    repo: str, mirror: str | None, expected: str
) -> None:
    assert ImageRef(repo, "t").render(mirror) == expected
