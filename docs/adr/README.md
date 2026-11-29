# Architecture Decision Records

Format: [Michael Nygard style](0001-record-architecture-decisions.md). Status values are `Proposed`, `Accepted`, `Superseded by ADR-XXXX` and `Deprecated`. All the ADRs below were accepted at the Phase 0 review (2026-11-29).

| ADR | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-modular-monolith-process-roles.md) | Modular monolith with ports and adapters, three process roles | Accepted |
| [0003](0003-python-toolchain.md) | Python toolchain and core libraries | Accepted |
| [0004](0004-custom-inference-gateway-and-router.md) | Custom inference gateway and router (not the LiteLLM proxy) | Accepted |
| [0005](0005-edge-gateway-api-ingress.md) | Edge: Kubernetes Gateway API or Ingress for TLS only, no Kong | Accepted |
| [0006](0006-postgres-source-of-truth-s3-mlflow-optional.md) | Postgres as the source of truth, S3 artifacts, MLflow as an optional mirror | Accepted |
| [0007](0007-reconciliation-controller-and-postgres-jobs.md) | Declarative reconciliation controller and a Postgres-backed job queue | Accepted |
| [0008](0008-runtime-adapter-workloadspec.md) | Runtime adapter produces an engine-agnostic WorkloadSpec | Accepted |
| [0009](0009-cluster-adapter-and-profiles.md) | Cluster adapter, cluster profiles, multi-cluster and bare-metal scope | Accepted |
| [0010](0010-configuration-and-secrets.md) | Layered configuration and secret references | Accepted |
| [0011](0011-model-artifact-delivery.md) | Model artifact delivery to inference pods | Accepted |
| [0012](0012-authn-authz-quotas.md) | API keys, project-scoped RBAC and quotas | Accepted |
| [0013](0013-observability.md) | Observability: OpenTelemetry, Prometheus, Loki, Grafana | Accepted |
| [0014](0014-no-gpu-development-and-testing.md) | GPU-less development and testing: mock runtime and kind with fake GPUs | Accepted |
| [0015](0015-cicd-and-environment-promotion.md) | CI/CD, image publishing and environment promotion | Accepted |
| [0016](0016-local-s3-storage-rustfs.md) | RustFS replaces MinIO as the local S3-compatible store | Accepted |
