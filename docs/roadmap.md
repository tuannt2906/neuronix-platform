# Implementation Roadmap

**Status:** Accepted (Phase 0, 2026-11-29)

The spec's six phases are kept. The diagram's five-phase grouping is folded into them (see gap analysis C2). **Phase 0** is this design. **Every phase ends with a review gate**: a report of what changed, what works, how to run it, the test results and the open issues, then approval before the next phase (spec §13).

Durations assume 1–2 engineers and are indicative only.

## Phase overview

```mermaid
gantt
    dateFormat  YYYY-MM-DD
    axisFormat  W%W
    section Design
    P0 Architecture and ADRs          :done, p0, 2026-11-29, 3d
    section Build
    P1 Foundation                     :p1, after p0, 10d
    P2 Model management               :p2, after p1, 10d
    P3 Inference serving (mock + docker + vLLM) :p3, after p2, 15d
    P4 Kubernetes integration         :p4, after p3, 15d
    P5 Observability and security     :p5, after p4, 10d
    section Release
    v0.1 first usable release         :milestone, after p5, 0d
    P6 Production hardening and multi-cluster :p6, after p5, 20d
```

## Phase 0: Architecture (this deliverable)
- **Output:** `docs/architecture/*`, `docs/adr/*`, `docs/api/contracts.md`, `docs/development/local-environment.md`, `docs/deployment/cluster-adapter.md` and this roadmap.
- **Gate:** passed. The design was approved on 2026-11-29 and the ADRs are Accepted.

## Phase 1: Foundation
**Scope**
- Repo skeleton per `repository-structure.md`: `pyproject.toml` (uv, ruff, mypy, pytest, import-linter), `.gitignore`, `.gitattributes`, `.pre-commit-config.yaml`, `.env.example`, `Makefile`, `scripts/setup.sh`, LICENSE and CONTRIBUTING.
- `core` (ids, errors, clock, logging, context), `config` (Settings, SecretProvider for env and file), `clusters/profile.py` (ClusterProfile schema and loader, plus the `neuronix clusters validate` CLI), `bootstrap` (Typer CLI, a container per role).
- `database` (async engine, UoW, Alembic). First migration: `projects`, `principals`, `role_bindings`, `api_keys`, `audit_logs` and `jobs`.
- `api` app skeleton: `/health`, `/ready`, problem+json errors, request-id middleware and `/metrics`.
- `gateway` app skeleton: `/health`, `/ready` and `/v1/models`, which returns an empty list.
- `workers`: leader elector and job queue (claim, retry, dead-letter) with a no-op handler.
- Dockerfile (multi-stage, non-root, one image for all roles). `compose.yaml` core profile: postgres, redis, minio, migrate, api, gateway and worker.
- CI `ci.yml`: lint, types, import-linter, unit, integration (testcontainers), gitleaks.

**Exit criteria**
- `make setup && make up` reaches healthy containers. `curl localhost:8000/health` and `curl localhost:8080/health` both return 200.
- `docker compose run --rm migrate` or `neuronix db upgrade` applies, downgrades and re-applies cleanly.
- `make check` passes. Unit tests need no network.
- CI is green on GitHub.

**Status (2026-11-29): implemented and verified locally and on GitHub Actions, awaiting review.** Deviations from the scope above: local S3 is RustFS instead of MinIO (ADR-0016); `monitoring/ops.py` hosts the shared `/health`, `/ready`, `/metrics` routes and `monitoring/middleware.py` the request-id and metrics middleware; `jobs.max_attempts` was added to the schema; the worker also exposes Prometheus metrics on its own port. Verified on a real Docker engine: integration tests, image build, `make up`, migration cycle.

## Phase 2: Model management
**Status (2026-11-30): implemented and verified locally** (298 unit and 37 integration tests on PostgreSQL and RustFS; GitHub CI not yet run for these commits). Unverified external behaviour is listed in [server-verification.md](operations/server-verification.md) (Hugging Face LFS fields, MLflow, your own S3 server).

**Scope:** `models` and `registry` modules. Migrations for `models`, `model_versions`, `model_aliases`, `alias_targets` and `version_approvals` (schema only). API endpoints for models and versions (presigned multipart upload, finalize with checksum), hub import job (HF-compatible, token via secret ref), the `RegistryBackend` (`none` and `mlflow`) with the `registry_sync` job, and the Compose `registry` profile (MLflow). API keys plus a minimal RBAC (`platform-admin` and `developer`) on the management API, and `make bootstrap`. `examples/model-registration/`.

**Exit (DoD: register a model, artifacts in MinIO, migrations work):** register a model, upload a multi-file artifact through the CLI or example script, see the objects in MinIO and the version `ready`. With the `registry` profile, the version appears in MLflow. Deleting a version that is in use returns 409 (tested with a fake deployment row).

## Phase 3: Inference serving (no GPU required, plus a vLLM adapter)
**Status (2026-11-30): implemented and verified locally; the vLLM adapter and anything GPU-related are not verified.** 512 unit and 51 integration tests; the whole path also ran on a real Docker engine (`make smoke-serving`: upload, `PENDING` to `READY`, chat and streaming through the gateway, usage in Postgres, drain and delete), and the official OpenAI SDK streams through the gateway in an integration test. Not done in this phase: the Compose `gpu` profile and `examples/` (the scripted equivalents are `scripts/smoke_serving.py` and the integration tests), TPM and concurrency quotas (Phase 5), embedding-task enforcement at the gateway. [server-verification.md](operations/server-verification.md) lists everything that needs a GPU or a cluster.

**Scope:**
- `runtimes`: base, `mock` (adapter and server) and `vllm` (adapter, golden tests, flags verified against the pinned image).
- `clusters`: the port, the `fake` and `docker` adapters, and the contract test suite.
- `deployment`: service, state machine, reconciler and endpoint publishing.
- `router`: policies, health filter and circuit breaker.
- `gateway`: chat, completions and embeddings with streaming; timeouts, cancellation and retry-before-first-byte; API-key auth; a basic Redis rate limit; usage events and the consumer.
- The `deployments`, `deployment_events`, `deployment_endpoints` and `usage_records` tables.
- Compose `gpu` profile (optional).
- `examples/model-deployment/` and `examples/inference-client/`.

**Exit (DoD: platform returns an endpoint, OpenAI-compatible requests work):**
- Locally without a GPU, `POST /deployments` with `engine=mock` goes through `PENDING → SCHEDULING → LOADING → READY`.
- The OpenAI SDK streaming example works through the gateway.
- Failure injection yields `FAILED` with the right reason codes. Deleting drains and then terminates.
- With a GPU host, the same flow works with `engine=vllm` on the `docker` adapter (optional at this gate).

## Phase 4: Kubernetes integration
**Status (2026-11-30): the code and charts are done and verified offline; nothing has run on a real cluster.** Done: the `kubernetes` adapter (server-side apply over `httpx`, in-cluster and kubeconfig access, observation into the normalised conditions, endpoints, GPU inventory; tested against a fake API server, in the shared adapter contract suite and through the reconciler; its manifests validate against the Kubernetes 1.31 schemas), the `model-fetcher` init container, `neuronix clusters validate --connect`, the `neuronix` and `neuronix-workload-cluster` Helm charts (lint, render of every overlay and optional feature, kubeconform: `make helm-check`) and [install.md](deployment/install.md). **Not done here, needs a cluster or CI:** kind, `kind-fake-gpu.sh` and the `e2e.yml` workflow; `build.yml` (image, Trivy, SBOM, GHCR, chart OCI); the bundled dev sub-charts; the real RKE2/GPU run. [server-verification.md](operations/server-verification.md) lists the checks in order.
**Scope:**
- The `kubernetes` cluster adapter (render, apply, observe, endpoints, inventory; choose the client library).
- The `model-fetcher` init container.
- Helm `neuronix` chart: roles, migration hook, edge modes, HPA, PDB, NetworkPolicy, values schema, and `values-dev`, `values-staging` and `values-production` with placeholders.
- Helm `neuronix-workload-cluster` chart.
- kind, `kind-fake-gpu.sh` and the `e2e.yml` workflow.
- `build.yml`: image, Trivy, SBOM, GHCR and chart OCI.
- GPU inventory API.
- `docs/deployment/install.md` and the new-cluster runbook.

**Exit (DoD: deploy with vLLM on a GPU cluster, reproducible configuration, CI passes, docs for a new cluster):**
- e2e on kind is green in CI.
- On a real RKE2 GPU cluster, installed **only** with chart plus values overlay plus cluster profile, a small vLLM model reaches `READY` and serves `/v1/chat/completions` (`tests/gpu` smoke).
- Zero source changes are needed between kind and the real cluster.

## Phase 5: Observability and security → v0.1 release
**Status (2026-11-30): the security controls and the observability assets are done and verified locally; no dashboard has been loaded into a running Grafana and the GPU metrics cannot be checked.** Done: audited `403`s (`access.denied`, written in their own transaction), key expiry, rotation with a grace period and per-key quotas, the full RBAC matrix as a table-driven test, `429` for requests, tokens and concurrency through Redis (verified on a real Redis, including atomic leases), gateway rejection metrics, deployment and cluster metrics from the worker, alert and recording rules (checked with `promtool`), three Grafana dashboards whose metrics are cross-checked against the code, the `observability` Compose profile, and [runbooks](operations/runbooks.md). **Not done:** Loki/Alloy log shipping, OpenTelemetry tracing, TLS guidance beyond the runbook note, GPU utilisation in the API (`utilization` is still `null`), and the `v0.1.0` tag (which needs the server checks). See [server-verification.md](operations/server-verification.md).

**Scope:** dashboards (platform, inference, GPU via DCGM, deployments) and alert rules; ServiceMonitor and PodMonitor; Loki through Alloy; OTel tracing (optional export); the Compose `observability` profile; the full RBAC matrix and projects; quotas (RPM, TPM, concurrency); key expiry and rotation; audit-log API; NetworkPolicies for model namespaces; pod security settings; TLS guidance; `SECURITY.md`; operations runbooks (rotate keys, restore DB).

**Exit (DoD: model health and GPU metrics observable, complete first release):**
- Grafana shows TTFT, TPOT, tokens/s and errors per model, plus GPU util, VRAM, temperature and power for the deployed model.
- An unauthorised role gets 403, and that is audited.
- Exceeding the quota returns 429.
- **Tag `v0.1.0`.** All twelve items of the spec §12 Definition of Done are checked off in the release notes.

## Phase 6: Production hardening and multi-cluster
**Status (2026-11-30): the parts that can be tested without a cluster or load are done; the production drills are not.** Done: a priority alias fails over between two clusters registered by configuration only (an integration test on real PostgreSQL and Redis: with the controller unable to see the outage the proxy retries and the circuit breaker opens, so no client sees an error; then the endpoint is withdrawn; then traffic returns), weighted canary distribution, the rollout gate (a deployment becomes `READY` for a new generation only when every pod runs it; replica-only changes restart nothing on Kubernetes), the promotion workflow (`POST /api/v1/models/{id}/versions/{v}/approvals`; clusters of the environments in `approvals.required_environments`, default `production`, only run approved versions), the hub's upstream bearer token for remote (ingress or Gateway API) clusters, Redis-down behaviour, `scripts/loadtest.py` and the operations runbooks. **Not done:** load-test baselines and recovery drills on real infrastructure (they need it), model autoscaling (KEDA: its own ADR), OIDC, cosign signing, per-cluster health in the router (by design the router does not drop healthy routes when the worker loses a cluster), and enforcement of the upstream token **at the spoke** (the operator's ingress must validate it). The exit (two real clusters, load report) is open: see [server-verification.md](operations/server-verification.md).

**Scope:** HA review (api, gateway and worker replicas, leader failover test); rolling updates and the `serving_generation` handover; canary through weighted aliases; autoscaling (gateway HPA; model replicas on queue depth using KEDA or a custom metrics adapter, as its own ADR); load tests and published baselines; failure-recovery tests (kill the leader, kill an engine pod, Redis down); backup and DR runbooks; promotion and approval workflow; OIDC; **hub-and-spoke multi-cluster** (multiple profiles, `ingress` / `gateway-api` exposure with an upstream token, per-cluster health in the router); cosign signing.

**Exit:** two clusters are registered by configuration only. One alias routes across both with priority failover, verified by killing one cluster's endpoints. Load-test report and recovery drills are documented.

## Definition of Done traceability (spec §12)

| DoD item | Phase |
|---|---|
| Cloned and initialised locally | P1 |
| Docker Compose starts the management services | P1 (core), P2 (MLflow) |
| Database migrations work | P1 |
| A model can be registered | P2 |
| Artifacts stored in MinIO | P2 |
| Deployed using vLLM on a GPU cluster | P3 (docker), P4 (K8s) |
| Usable inference endpoint returned | P3 |
| OpenAI-compatible requests work | P3 |
| Model health and GPU metrics observable | P3 (health), P5 (GPU dashboards) |
| Deployment configuration reproducible | P4 |
| CI pipeline passes | P1 onward |
| Docs for deploying to a new cluster | P4 |
