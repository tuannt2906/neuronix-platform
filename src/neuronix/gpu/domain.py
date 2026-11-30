"""GPU fit checks. The platform never schedules GPUs: kube-scheduler (or the Docker host) does.

It only refuses deployments that cannot possibly work, so they fail fast with a clear reason
instead of sitting ``Unschedulable``. This is an admission check, not scheduling intelligence.
"""

from dataclasses import dataclass

HEADROOM = 0.92  # keep room for activations, CUDA context and KV cache


@dataclass(frozen=True, slots=True)
class FitResult:
    ok: bool
    reason: str = ""


def fit(
    *,
    required_gib: float | None,
    class_memory_gib: float,
    gpus_per_replica: int,
    max_gpus_per_replica: int,
) -> FitResult:
    if gpus_per_replica > max_gpus_per_replica:
        return FitResult(
            False,
            f"the GPU class allows at most {max_gpus_per_replica} GPU(s) per replica, "
            f"{gpus_per_replica} requested",
        )
    if required_gib is not None and gpus_per_replica > 0:
        available = class_memory_gib * gpus_per_replica * HEADROOM
        if required_gib > available:
            return FitResult(
                False,
                f"the model needs about {required_gib:g} GiB but {gpus_per_replica} x "
                f"{class_memory_gib:g} GiB GPU(s) offer {available:.1f} GiB usable",
            )
    return FitResult(True)
