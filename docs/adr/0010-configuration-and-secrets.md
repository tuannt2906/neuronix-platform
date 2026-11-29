# ADR-0010: Layered configuration and secret references

**Status:** Accepted · **Date:** 2026-11-29

## Context
Spec §2.2 forbids hardcoding IPs, GPU IDs, endpoints, credentials, namespaces, model paths and infrastructure configuration. The same image must run locally, in CI and in several clusters.

## Decision
- **Settings precedence**, lowest to highest:
  1. Code defaults. These are only safe and local, such as `localhost`.
  2. `configs/base.yaml`.
  3. The file named by `NEURONIX_CONFIG_FILE` (a mounted ConfigMap in K8s).
  4. Environment variables `NEURONIX__SECTION__KEY`.
  5. `*_FILE` variables pointing at mounted secret files.
- **Secrets are references, never values, in config and in the DB.** A `SecretRef` URI takes one of the forms `env://VAR`, `file:///path` or `k8s-secret://namespace/name#key`. The `SecretProvider` port resolves them, and a Vault provider can be added later. Resolved secrets are `SecretStr` and are never logged.
- **Repo contents:** `configs/*.yaml` and `values-*.yaml` with **placeholders only**, `*.example.yaml` for templates, and `.env.example`. Real environment and cluster overlays live in a **private ops repository** or in GitHub Environments.
- **Production secrets** are managed by Kubernetes Secrets, ideally synced by External Secrets Operator, Sealed Secrets or SOPS. Which one is an environment choice, and the chart only consumes Secret names.
- **Guards:** `gitleaks` in pre-commit and CI. A unit test fails if default settings contain non-localhost hosts. `values.schema.json` rejects inline secret values for fields declared as refs.

## Consequences
- The same artifact runs everywhere. Configuration review happens in the ops repo.
- Developers need the ops-repo pattern explained, so `docs/deployment/` will include it.

## Alternatives considered
- **Committing real per-cluster values to this repo.** A leak risk, and it couples the public repo to specific infrastructure. Rejected.
- **Storing secrets encrypted in the DB.** Key management becomes our problem. Rejected.
