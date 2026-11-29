# ADR-0014: GPU-less development and testing: mock runtime and kind with fake GPUs

**Status:** Accepted · **Date:** 2026-11-29

## Context
Spec §6 and §9: developers may not have NVIDIA GPUs, and the core test suite must not need GPUs. Deployment controller tests, Kubernetes tests and failure-recovery tests are still required.

## Decision
- **`mock` is a first-class engine.** It has a `RuntimeAdapter` plus an OpenAI-compatible server (`neuronix mock-runtime`). It offers configurable TTFT and TPOT, startup delay, failure injection and vLLM-like metric names. It is exercised by the same flows as real engines.
- **Test pyramid:**

  | Layer | Needs | Runs in CI |
  |---|---|---|
  | unit | nothing | every PR |
  | contract (adapters) | fakes, plus Docker for real-backend variants | every PR |
  | integration | Docker (testcontainers: Postgres, Redis, MinIO, MLflow) | every PR |
  | e2e | kind, Helm, mock runtime and **fake `nvidia.com/gpu` capacity** patched onto nodes | every PR to main (or nightly if too slow) |
  | load | Compose or kind with the mock runtime (router and gateway overhead) | nightly / manual |
  | gpu | a real GPU cluster or runner (`@pytest.mark.gpu`) | manual / release gate |

- Failure-recovery tests use mock failure modes and the `fake` cluster adapter's scripted outcomes: pod crash, unschedulable, artifact fetch error, mid-stream disconnect.

## Consequences
- Almost all logic is verifiable on a laptop and in CI. Real-GPU validation is a deliberate release gate (Phase 4 exit), not an everyday dependency.
- Mock fidelity has to be maintained as real engine behaviour is learned. Differences found on GPUs are fed back into the mock.

## Alternatives considered
- **CPU inference with tiny real models only.** Slow and flaky in CI, and it cannot simulate failures. It is kept as an optional local profile only.
- **The NVIDIA GPU Operator in "fake" mode.** No supported equivalent is assumed. Patching the extended resource is simple and sufficient.
