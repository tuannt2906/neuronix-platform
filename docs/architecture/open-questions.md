# Open Questions

Decisions still open for the project owner. Each has a **default** that the project follows until it is changed. Decided items are recorded in the [ADRs](../adr/README.md).

| # | Question | Default | Affects |
|---|---|---|---|
| Q3 | License | Apache-2.0 (in `LICENSE`) | repository |
| Q4 | Container registry and owner | GHCR, `ghcr.io/<owner>/neuronix` (configurable) | `build.yml`, Helm values |
| Q5 | First real GPU cluster for the Phase 4 gate: RKE2 version, GPU model, ingress or Gateway controller, internet or air-gapped | RKE2 with GPU Operator and internet access; Traefik on RKE2 1.36 and later, otherwise the existing controller | Phase 4 gate, cluster profile example |
| Q6 | Is each GPU cluster's Kubernetes API reachable from the hub, or is a pull-based agent needed | Reachable (push model) | Phase 6 scope |
| Q7 | Production PostgreSQL, Redis and S3: existing services, or must the chart provide them | External services; bundled only for dev | Helm values |
| Q8 | Human login: API keys only, or SSO (OIDC) earlier | API keys in v1, OIDC in Phase 6 | security |
| Q9 | Deploy mechanism: `helm upgrade` from Actions through self-hosted runners, or GitOps (Argo CD, Rancher Fleet) | Helm via Actions, GitOps-compatible | ADR-0015 |
| Q10 | May prompts and responses ever be logged (compliance) | Off; per-project opt-in later | ADR-0013 |
| Q11 | TEI or Triton needed before v0.1, or is vLLM-served embeddings enough | vLLM only for v0.1 | Phase 3 scope |
| Q12 | Tenant isolation: logical isolation in a shared model namespace, or a namespace or node pool per project | Shared namespace, logical isolation | cluster profile, RBAC |

Decided: package name `neuronix` (Q1), English architecture and API docs with a Vietnamese README (Q2), RustFS instead of MinIO for local S3 ([ADR-0016](../adr/0016-local-s3-storage-rustfs.md)).
