# Architecture Review & Gap Analysis

**Status:** Accepted (Phase 0, 2026-11-29)
**Inputs:** `docs/PROJECT_SPECIFICATION.md` (the *spec*), `docs/architecture_diagram.png` (the *diagram*)
**Output of:** Spec §13 Step 1

This document records what the spec and diagram get right, where they conflict, and what is missing. Each gap names the design document or ADR that resolves it.

---

## 1. What is sound and is kept

| Area | Assessment |
|---|---|
| Separating the management plane from cluster execution | Correct. This is the core of the multi-cluster story and is kept (ADR-0009). |
| A runtime adapter interface instead of vLLM coupling | Correct. It becomes the `RuntimeAdapter` port (ADR-0008). |
| A deployment lifecycle that tells "running" apart from "ready" | Correct and essential. It is enforced by a serving check in the controller (see `component-design.md` §5). |
| "Do not claim GPU-aware scheduling" | Correct. The router routes on health and load. GPU telemetry feeds admission checks and dashboards only. |
| "Avoid premature microservices" | Correct. The platform is a modular monolith with process roles (ADR-0002). |
| A mock inference mode | Correct. It is promoted to a first-class runtime (`mock`) so that every flow can be tested without GPUs (ADR-0014). |
| One cluster first, with multi-cluster behind an interface | Correct. `ClusterAdapter` is designed for N clusters, and the first release targets one (ADR-0009). |

## 2. Conflicts between the spec and the diagram

| # | Conflict | Spec says | Diagram says | Resolution |
|---|---|---|---|---|
| C1 | Repository layout | `src/ai_platform/<module>/`, `deploy/helm`, `deploy/docker` | `services/gateway`, `services/router`, `services/model-service`, top-level `charts/`, `manifests/`, `docker/` | Keep the **spec's single package**, because `services/*` implies microservices, which the spec forbids. Rename the package to `neuronix` (see `repository-structure.md`). |
| C2 | Number of phases | 6 phases | 5 phases with different groupings; for example, it puts "Deploy K8s cluster" in phase 2 | Use a **6-phase roadmap plus Phase 0 (design)**, aligned to the spec. Installing the cluster itself (RKE2 and GPU Operator) is a **prerequisite**, not platform work (`roadmap.md`). |
| C3 | Engines | vLLM, SGLang, Triton | It adds **TEI** for embeddings | vLLM serves embeddings in v1. TEI is a candidate adapter for after v1. The `RuntimeAdapter` port makes adding it a contained change. |
| C4 | Who does auth and rate limiting | The API Gateway (Kong/Nginx/Envoy) **and** the Router (LiteLLM) both list them | Both boxes list Auth/RBAC/Rate limit | **A single owner:** the `inference-gateway` process. The edge proxy only terminates TLS and routes L7 (ADR-0004, ADR-0005). |
| C5 | Model types | LLM, plus embeddings via endpoints | Separate LLM, VLM and Embedding pod pools | Model `task` is metadata (`chat`, `completion`, `embedding`, `vision-chat`). The pod pools in the diagram are just deployments with different GPU classes. No separate subsystems. |
| C6 | Example values | — | `values.yaml` example hardcodes `imageRegistry: ghcr.io/your-org`, `host: ai.example.com` | Fine as placeholders. Real per-cluster values **must live outside this repo** (ADR-0010). |

## 3. Gaps (missing or under-specified)

Severity: **H** blocks a production release, **M** needed before the first real cluster, **L** can wait.

### 3.1 Control and data plane

| # | Gap | Sev | Why it matters | Resolution |
|---|---|---|---|---|
| G1 | **No reconciliation model.** Deployment is described as a one-shot submit. | H | Clusters drift: pods get evicted, nodes fail, someone runs `kubectl delete`. Imperative deploys cannot self-heal or report the truth. | A declarative desired state in Postgres, with a controller loop that converges the actual state (ADR-0007). |
| G2 | **The controller's HA and concurrency are unspecified.** | H | Two controller replicas would fight over the same deployments. | Leader election via a Postgres advisory lock, plus idempotent server-side apply (ADR-0007). |
| G3 | **The cross-cluster inference path is undefined.** The diagram shows the router and pods in one cluster only. | H | When a model runs in cluster B, how does a gateway in cluster A reach it? | A per-cluster `exposure` mode: `service-dns` (same cluster) or `ingress` / `gateway-api` (remote, over TLS with an upstream token). See `docs/deployment/cluster-adapter.md` §6. |
| G4 | **Replica-level load balancing is ambiguous.** The spec wants least-connections across replicas, but a K8s `Service` already balances them. | M | The router cannot do least-connections if it only sees one ClusterIP. | In `service-dns` mode the controller publishes **per-pod endpoints** (from a headless Service and EndpointSlices) and the router balances them. In remote modes the router balances per deployment and the remote ingress balances the pods. This limitation is documented, not hidden. |
| G5 | **Request lifecycle details are missing**: timeouts per phase, client-disconnect cancellation, retry safety for streams. | H | Without them, leaked GPU work and duplicate generations. | Timeouts for connect, TTFT, idle and total. Upstream calls are cancelled on client disconnect. Retries only happen **before the first byte** is sent (`component-design.md` §7). |
| G6 | **No overload semantics.** "Handle overload" is undefined. | M | | A per-deployment in-flight cap and per-key concurrency limits. Overload returns `429` (a quota) or `503` (capacity) with `Retry-After`. |
| G7 | **Token accounting for streaming responses** is unspecified. | M | Usage and quotas based on tokens need counts even when streaming. | Request usage from the upstream in the final stream chunk. Where an engine cannot report it, mark the count `estimated`. Verify per engine in Phase 3. |

### 3.2 Models and artifacts

| # | Gap | Sev | Why it matters | Resolution |
|---|---|---|---|---|
| G8 | **The source of truth is ambiguous** between Postgres and MLflow, which overlap on versions, metadata and approval. | H | Two writable registries will diverge. | **Postgres is authoritative.** MLflow is an optional, write-through mirror for lineage and UI (ADR-0006). |
| G9 | **Large-artifact upload path.** Uploading 10–200 GB through a FastAPI process or the MLflow proxy is not viable. | H | Timeouts and memory blowups. | Presigned multipart upload straight to S3, then a `finalize` call that verifies size and checksums. HF import runs as a background job (ADR-0006, ADR-0011). |
| G10 | **How the weights reach the GPU pod** (cold start, caching, credentials) is undefined. | H | This dominates time-to-ready and failure modes. | An init container fetches from S3 into a volume, with an optional node-local cache class per cluster (ADR-0011). |
| G11 | **Lifecycle integrity**: deleting a model or version that a deployment still uses. | M | | Soft-delete (`archived`). Deletion of an active version is refused with `409`. |
| G12 | **Gated HF models** (HF token), licence metadata and checksums. | M | | An HF token comes from the secret provider per project. Licence and digest are stored on `model_versions`. |
| G13 | **The promotion and approval workflow** is listed but not specified. | L | | `model_version_approvals` for each environment. Deployments to an environment marked `requires_approval` are rejected until the version is approved (Phase 6, with the schema reserved in Phase 2). |

### 3.3 Clusters and GPUs

| # | Gap | Sev | Why it matters | Resolution |
|---|---|---|---|---|
| G14 | **No cluster profile schema.** "Deploy by configuration only" requires one concrete document per cluster. | H | Without it, cluster differences leak into code. | A `ClusterProfile` schema covering access reference, namespaces, storage, GPU classes, selectors, tolerations, registry, exposure and artifact endpoint (`cluster-adapter.md` §4). |
| G15 | **How cluster credentials are stored** is undefined. | H | Kubeconfigs are highly privileged. | Store **references** only (`credentials_ref`), never kubeconfig content, in the DB. Each target cluster gets a scoped ServiceAccount (ADR-0009, ADR-0010). |
| G16 | **The GPU inventory source** is undefined. | M | `GET /api/v1/gpu/resources` needs real data. | Allocatable counts come from the K8s node API. The GPU model and memory come from GPU Feature Discovery labels (verify label names in Phase 4). Utilization comes from DCGM through Prometheus. |
| G17 | **GPU heterogeneity and MIG.** | M | Different clusters expose different resource names and node labels. | `gpu_classes` in the cluster profile map a logical class such as `a100-80g` to a resource name, node selector, tolerations and memory. MIG profiles are just other resource names. |
| G18 | **Fit and admission checks** before scheduling. | M | Without them, a deployment that cannot fit sits Pending forever. | The controller checks `required_gpu_memory` against `class.memory × gpus_per_replica` and `tensor_parallel_size == gpus_per_replica` before applying. A `SCHEDULING` timeout leads to `FAILED(Unschedulable)`. |
| G19 | **Bare metal** is listed as a target but never designed. | M | | Production bare metal means **RKE2 installed on bare-metal nodes**, the same adapter. A single GPU host without K8s uses the `docker` adapter, which is supported for dev and single-node only (ADR-0009). |
| G20 | **Air-gapped clusters and per-cluster image registries.** | M | Many GPU clusters cannot pull from the internet. | `image_registry` and `image_pull_secrets` per cluster profile. Runtime images are referenced as `repository + tag` and resolved against the cluster registry. |

### 3.4 Security and tenancy

| # | Gap | Sev | Why it matters | Resolution |
|---|---|---|---|---|
| G21 | **The tenancy model is missing.** The diagram mentions multi-tenant, the spec mentions quotas, and neither defines a tenant. | H | RBAC, quotas, usage and model visibility all need a scope. | `Project` is the tenancy unit. Users and service accounts get role bindings per project (ADR-0012). |
| G22 | **How API keys are stored and rotated.** | H | | Keys are only shown on creation. The DB stores a prefix and an HMAC-SHA256 with a server pepper. Keys can have an expiry and be revoked (ADR-0012). |
| G23 | **Auth on the management API** (human users) is unspecified. | M | | API keys in v1. OIDC is deferred to Phase 6 behind the `Authenticator` port. |
| G24 | **NetworkPolicies, pod security and egress** for model pods. | M | | Model namespaces default-deny. Ingress only from the gateway and monitoring. Egress only to DNS and the artifact endpoint (Phase 5). |
| G25 | **Who gets audited.** | M | | Every management-API mutation and every key event is audited. Inference requests are recorded as usage, not as audit entries. |

### 3.5 Operations and delivery

| # | Gap | Sev | Why it matters | Resolution |
|---|---|---|---|---|
| G26 | **Database migrations in K8s.** | H | | A Helm `pre-install` / `pre-upgrade` hook Job running `neuronix db upgrade`. Migrations must stay backward-compatible for one release. |
| G27 | **The ingress controller choice is outdated.** The spec lists NGINX. | H | The community `ingress-nginx` project was retired in March 2026, and RKE2 makes Traefik the default for new clusters from v1.36 onward. | The chart supports `Ingress` (any class) **or** Gateway API `HTTPRoute`. It never depends on controller-specific annotations (ADR-0005). |
| G28 | **Where real deployment configuration lives.** | H | Committing real `values-production.yaml` with hostnames is a leak risk. | The repo holds `values-*.yaml` with placeholders only. Real overlays go in a private ops repo or GitHub Environments (ADR-0010, ADR-0015). |
| G29 | **Backup and disaster recovery** for Postgres and MinIO. | M | | Documented runbook in Phase 6. The platform should not run stateful services itself in production. External Postgres and S3 are recommended. |
| G30 | **Windows development.** The developer machine is Windows 11, but the spec assumes `make` and `bash`. | M | | Docker Desktop with the WSL2 backend. Run the repo **inside the WSL2 filesystem**. `.gitattributes` forces LF (`development/local-environment.md`). |
| G31 | **The no-GPU test path for Kubernetes** is undefined. | M | "Kubernetes deployment tests" need GPUs otherwise. | A kind cluster with a fake `nvidia.com/gpu` extended resource patched onto nodes, running the mock runtime (ADR-0014). |
| G32 | **Model endpoint versioning and rollout** (a new version under the same alias). | L | | Aliases with weighted targets enable blue/green and canary at the router (Phase 6). |

## 4. Facts to verify during implementation

These items depend on the behaviour of external projects. They are deliberately **not** treated as settled:

| Item | Verify in |
|---|---|
| The exact vLLM readiness semantics. `/health` may only report engine liveness, and a stronger generation check may be opt-in. | Phase 3 |
| The SGLang `/health_generate` behaviour and its cost under load | Phase 3 (adapter work) |
| The Triton `/v2/health/ready` and per-model ready endpoints | Phase 3+ |
| The vLLM CLI flags for TP, max model length, LoRA and served model name, against the pinned image version | Phase 3 |
| Whether each engine supports `stream_options.include_usage` | Phase 3 |
| Whether a vLLM CPU image is usable for an optional local "real model" profile | Phase 3 |
| The GPU Feature Discovery node label names for product and memory | Phase 4 |
| The DCGM exporter metric names used in dashboards | Phase 5 |
| Promtail versus Grafana Alloy as the log shipper (Alloy is presumed) | Phase 5 |
| The Kubernetes Python client choice (`kubernetes_asyncio` vs `lightkube`) | Phase 4 |
