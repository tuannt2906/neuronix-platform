# ADR-0013: Observability: OpenTelemetry, Prometheus, Loki, Grafana

**Status:** Accepted · **Date:** 2026-11-29

## Context
Spec §4.8 lists infrastructure metrics, inference metrics (RPS, tokens/s, TTFT, TPOT, latency, errors, queue depth, KV cache) and GPU metrics, using Prometheus, Grafana, DCGM, Loki and OpenTelemetry.

## Decision
- **Metrics.** Each process exposes `/metrics` in Prometheus format.
  - The gateway measures **client-perceived** TTFT, TPOT, e2e latency and tokens.
  - Engine-internal metrics (queue depth, KV cache usage) are **scraped from engine pods**, and `RuntimeAdapter.metric_mapping` documents the name mapping per engine.
  - GPU metrics come from the **DCGM exporter** deployed by the GPU Operator.
  - Model pods are labelled with `neuronix.io/deployment-id` and `neuronix.io/model` for joins.
- **Logs.** JSON to stdout through structlog, with `request_id`, `trace_id`, `deployment_id` and `principal_id` (never prompts or keys by default). Shipped to Loki by Grafana Alloy in clusters and locally. Verify Alloy vs Promtail in Phase 5.
- **Traces.** The OpenTelemetry SDK covers FastAPI, httpx, SQLAlchemy and Redis. Export over OTLP to a collector is **optional** (`observability.tracing.enabled`). `traceparent` is propagated to engines.
- **Dashboards and alerts as code** in `deploy/observability/`: Platform overview, Inference (per model), GPU (DCGM), Deployments (states, reconcile errors). These are used by both Compose and Helm.
- **The chart integrates; it does not install.** `ServiceMonitor`, `PodMonitor` and dashboard ConfigMaps are created only if the Prometheus Operator and Grafana sidecar are present. kube-prometheus-stack, Loki and the GPU Operator are cluster prerequisites.
- **Prompt and response logging** is off by default, and is an explicit per-project opt-in with retention limits. This is a privacy decision.

## Consequences
Vendor-neutral, and the same dashboards work everywhere. "GPU metrics observable" (spec §12) depends on the cluster having the GPU Operator and DCGM, which is documented as a prerequisite.

## Alternatives considered
Bundling a full monitoring stack in the platform chart. It conflicts with existing cluster monitoring. Rejected (it is offered only in Compose for development).
