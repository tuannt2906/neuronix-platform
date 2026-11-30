import pytest

from neuronix.gpu.domain import FitResult, fit


@pytest.mark.parametrize(
    ("required", "mem", "gpus", "max_gpus", "ok"),
    [
        (None, 80, 1, 8, True),  # unknown requirement: nothing to check
        (70, 80, 1, 8, True),  # 70 <= 80 * 0.92
        (74, 80, 1, 8, False),  # 74 > 73.6
        (140, 80, 2, 8, True),  # tensor parallel adds memory
        (300, 80, 2, 8, False),
        (10, 24, 0, 8, True),  # CPU-only deployments skip the memory check
        (10, 24, 4, 2, False),  # more GPUs than the class allows per replica
    ],
)
def test_fit(required: float | None, mem: float, gpus: int, max_gpus: int, ok: bool) -> None:
    result = fit(
        required_gib=required,
        class_memory_gib=mem,
        gpus_per_replica=gpus,
        max_gpus_per_replica=max_gpus,
    )
    assert result.ok is ok
    assert bool(result.reason) is (not ok)


def test_messages_explain_the_shortfall() -> None:
    result = fit(required_gib=100, class_memory_gib=24, gpus_per_replica=1, max_gpus_per_replica=8)
    assert result == FitResult(
        False, "the model needs about 100 GiB but 1 x 24 GiB GPU(s) offer 22.1 GiB usable"
    )
