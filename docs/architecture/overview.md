# Architecture Overview

**Status:** Accepted (Phase 0, 2026-11-29)
**Related:** [Gap analysis](review-and-gap-analysis.md) · [Component design](component-design.md) · [Diagrams](diagrams/) · [ADRs](../adr/)

## 1. One-paragraph summary

Neuronix is a **modular monolith**: one Python package (`neuronix`), shipped as one container image, which runs as **three process roles**:

- **`api`** is the management plane REST API.
- **`gateway`** is the OpenAI-compatible inference data plane.
- **`worker`** runs the deployment controller and background jobs.

A fourth role, **`mock-runtime`**, is a fake inference engine for GPU-less development and tests.

All platform state lives in **PostgreSQL**. **Redis** holds only ephemeral state: rate-limit counters, caches and pub/sub invalidation. Model weights live in **S3-compatible storage**, with MinIO used locally. **MLflow** is an optional mirror for lineage. The `worker` reconciles the desired deployments into real workloads through two ports:

- a **`RuntimeAdapter`**, which knows *how to run an engine* (vLLM, SGLang, Triton or mock);
- a **`ClusterAdapter`**, which knows *where and how to schedule* (Kubernetes/RKE2, Docker or fake).

Moving to a new GPU cluster therefore means writing a new **cluster profile** (configuration), never new code.

## 2. Logical architecture

```text
                    ┌─────────────────────── MANAGEMENT PLANE ───────────────────────┐
 Users / Apps ──TLS──► Edge (Ingress/Gateway API, TLS only)                           │
                    │     │                                   │                       │
                    │     ▼                                   ▼                       │
                    │  gateway  (/v1/*)                     api  (/api/v1/*)          │
                    │  auth · quota · router · proxy        models · deployments ·    │
                    │     │          ▲                      clusters · keys · audit   │
                    │     │          │ endpoint table               │                 │
                    │     │          │ (Postgres + Redis notify)    │ desired state   │
                    │     │          │                              ▼                 │
                    │     │       worker  ── controller loop ── PostgreSQL            │
                    │     │          │      job runner            Redis   S3/MinIO    │
                    │     │          │                            MLflow (optional)   │
                    └─────┼──────────┼────────────────────────────────────────────────┘
                          │          │ ClusterAdapter (K8s API / Docker API)
              inference   │          ▼
              traffic     │   ┌──────── EXECUTION PLANE (per cluster) ────────┐
                          └──►│ model Deployments (vLLM/SGLang/Triton/mock)   │
                              │ GPU Operator · DCGM exporter · Prometheus     │
                              └───────────────────────────────────────────────┘
```

Rendered diagrams are in [`diagrams/`](diagrams/).

## 3. Process roles

| Role | Entrypoint | Scales on | Statefulness | Owns |
|---|---|---|---|---|
| `api` | `neuronix api` | Management request rate. It is low traffic, so 2 replicas suffice for HA. | Stateless | Management REST, OpenAPI, RBAC enforcement, audit writes, presigned uploads |
| `gateway` | `neuronix gateway` | Inference concurrency. HPA uses CPU and in-flight count. | Stateless, with an in-memory endpoint cache | `/v1/*`, API-key auth, quotas, routing, streaming proxy, usage events, inference metrics |
| `worker` | `neuronix worker` | Job backlog. The controller loop is leader-only. | Stateless | Deployment reconciliation, endpoint discovery, health probes, HF import, usage aggregation, cluster inventory sync |
| `mock-runtime` | `neuronix mock-runtime` | n/a (dev and test only) | Stateless | A fake OpenAI-compatible engine with configurable latency and failures |
| migration job | `neuronix db upgrade` | Runs once per release | — | Alembic migrations |

**Why three roles and not one process or ten services.** The roles have very different scaling profiles and blast radii. The gateway is latency-critical and must not be starved by a management-API bug, and the controller must run as a singleton. Splitting further would add network hops and deployment overhead without independent teams or independent release cadences to justify it. See ADR-0002.

## 4. Technology decisions

| Concern | Decision | Rejected and deferred alternatives | ADR |
|---|---|---|---|
| Language and runtime | Python 3.12, FastAPI, Pydantic v2, asyncio | — | 0003 |
| Toolchain | `uv`, `ruff`, `mypy`, `pytest`, Alembic, SQLAlchemy 2 (async) with `asyncpg` | Poetry, flake8/black | 0003 |
| Architecture style | Modular monolith with ports and adapters, three process roles | Microservice per module | 0002 |
| Edge | Kubernetes **Gateway API or Ingress**, any conformant controller (Traefik on RKE2, Envoy Gateway, NGINX Gateway Fabric). TLS and L7 routing only. | Kong (duplicates auth), community ingress-nginx (retired) | 0005 |
| Router and unified API | **Custom** `gateway` and `router` modules | The LiteLLM proxy as the core. It stays a possible future *upstream provider adapter*. | 0004 |
| Inference engines | vLLM first. SGLang and Triton come as adapters later. `mock` exists for dev and test. | Hard-coding vLLM APIs | 0008 |
| Metadata store | PostgreSQL, the single source of truth | MLflow as the source of truth | 0006 |
| Artifacts | S3 API (MinIO locally or on-prem, any S3 in the cloud) with a direct presigned upload | Streaming uploads through the API or MLflow | 0006, 0011 |
| Registry and lineage | MLflow **optional**, write-through mirror (`registry.backend: none or mlflow`) | — | 0006 |
| Background work | Postgres-backed job queue (`SKIP LOCKED`) and a leader-elected reconciler | Celery, RQ, Kafka | 0007 |
| Cache and limits | Redis: token buckets, key cache, pub/sub | Postgres-only rate limiting | 0012 |
| Orchestration | Kubernetes and RKE2 through `ClusterAdapter`. Docker is for dev and single-node. | A custom distributed control plane | 0009 |
| GPU | NVIDIA GPU Operator, which is a **cluster prerequisite** and not installed by our chart | — | 0009 |
| Configuration | `pydantic-settings` layering (defaults → YAML → env → secret files). Secrets are **references**. | — | 0010 |
| Observability | OpenTelemetry SDK, Prometheus metrics, JSON logs to Loki through Alloy, Grafana dashboards as code, DCGM exporter | Vendor APM | 0013 |
| Auth | API keys (HMAC-hashed) plus project-scoped RBAC. OIDC is deferred. | Delegating to Kong | 0012 |
| No-GPU testing | `mock` runtime and a kind cluster with a fake GPU extended resource | — | 0014 |
| CI/CD | GitHub Actions, GHCR, GitHub Environments with required reviewers, GitOps-compatible | Auto-deploy to production | 0015 |

## 5. Deployment topologies

| Topology | Use | Management plane | Model workloads | Inference path |
|---|---|---|---|---|
| **T0 — Local** | Developer laptop, no GPU | Docker Compose | `docker` adapter → `mock-runtime` containers | gateway → container DNS |
| **T0-K — Local K8s** | Kubernetes e2e tests without a GPU | kind (Helm chart) | `kubernetes` adapter → mock pods with a fake GPU resource | `service-dns` |
| **T1 — Single cluster** | First production install, the v1 target | `neuronix-system` namespace | `kubernetes` adapter, same cluster, `neuronix-models` namespace | `service-dns` (per-pod endpoints) |
| **T2 — Hub and spoke** | Several GPU clusters (Phase 6) | Hub cluster, CPU only | `kubernetes` adapter per spoke with a scoped ServiceAccount | `ingress` / `gateway-api` per spoke (TLS and an upstream token) |
| **T3 — Agent (future)** | Spokes behind firewalls with no inbound API access | Hub | A future `agent` adapter. The spoke pulls its desired state. | Through the spoke's own gateway |

**"Deploy to a cluster" has two meanings, and they are designed separately:**

1. **Installing the platform** (the `api`, `gateway` and `worker` roles) into a cluster uses the Helm chart `deploy/helm/neuronix` with a values overlay. See [`docs/deployment/cluster-adapter.md`](../deployment/cluster-adapter.md) §8.
2. **Placing model workloads** onto a registered cluster uses `ClusterAdapter` with a cluster profile. See [`docs/deployment/cluster-adapter.md`](../deployment/cluster-adapter.md).

The second meaning needs an optional companion chart, `deploy/helm/neuronix-workload-cluster`. It prepares a GPU cluster to receive workloads: namespace, ServiceAccount and RBAC, NetworkPolicies, model-cache storage and an optional ServiceMonitor.

## 6. Guardrails (non-goals for v1)

- **No GPU-aware routing claims.** The router uses health and in-flight load. GPU telemetry is used for admission and display.
- **No GPU memory sharing** between model processes. Each replica gets whole GPUs or MIG slices through the device plugin. Time-slicing is not assumed.
- **No custom scheduler.** kube-scheduler places pods. The platform only checks that a deployment can fit.
- **No service mesh requirement.** mTLS between services is optional and environment-provided.
- **No stateful services in production charts.** Postgres, Redis and S3 are external dependencies. Bundled dev-grade sub-charts are allowed for `values-dev.yaml` only.
- **Multi-cluster is an interface first.** v1 ships one cluster. N clusters is Phase 6.
