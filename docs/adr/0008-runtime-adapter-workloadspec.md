# ADR-0008: Runtime adapter produces an engine-agnostic WorkloadSpec

**Status:** Accepted · **Date:** 2026-11-29

## Context
The platform must support vLLM, SGLang and Triton, with TEI a candidate later, without coupling to vLLM APIs (spec §4.4). Engines differ in CLI flags, health and readiness endpoints, metrics names, LoRA support and API compatibility (Triton is not OpenAI-compatible natively). Clusters differ in how things are scheduled. These two kinds of variation must not multiply into N×M code paths.

## Decision
- A `RuntimeAdapter` turns (model version, engine params, logical resources) into a **`WorkloadSpec`**: image, args, env, ports, probes, logical GPU class and count, and model mount. It also implements `check_serving` (verifies the model is loaded and answering) and `metric_mapping`.
- Each engine declares a **strict Pydantic params model**, such as `VllmParams`, with `extra="forbid"`. Its JSON schema is exposed at `GET /api/v1/engines`. A raw `extra_args` field is for admins only.
- Each engine declares its **capabilities**: tasks, streaming, LoRA, tensor parallelism, `usage_in_stream` and OpenAI compatibility. The gateway only routes a task to an engine that declares that task.
- **Engines that are not OpenAI-compatible** (Triton) must be fronted by a protocol shim before they can serve `/v1` traffic. Until then they are limited to `task=custom`, which is not routable on `/v1`. This is decided when the Triton adapter is built (post-v1).
- Engine images and tags are **configuration** (`runtimes.<engine>.image`), not constants. The default tag is pinned and bumped through PRs.
- Exact flags and health endpoints are verified against the pinned engine version in Phase 3. Golden-file tests lock the rendered spec.

## Consequences
Adding an engine means one new adapter module and its tests, with no changes to clusters, the router or the API. Engine version upgrades are reviewable configuration changes with golden-test diffs.

## Alternatives considered
Engine-specific Helm templates selected by the controller. That spreads engine knowledge into YAML templating, which is hard to unit test. Rejected.
