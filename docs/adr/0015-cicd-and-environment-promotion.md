# ADR-0015: CI/CD, image publishing and environment promotion

**Status:** Accepted · **Date:** 2026-11-29

## Context
Spec §8 lists ten CI/CD steps, forbids automatic production deploys from every commit, and requires separate dev, staging and production workflows. Target clusters may be private and not reachable from GitHub-hosted runners.

## Decision
- **Workflows:**
  - `ci.yml` runs on PRs and on main: lint, types, import-linter, unit, integration, helm lint and kubeconform, gitleaks.
  - `e2e.yml` runs kind and the mock runtime.
  - `build.yml` runs on main and on tags: buildx, a Trivy scan that fails on HIGH or CRITICAL with fixes available, an SBOM, and a push to GHCR tagged `:sha` and `:vX.Y.Z`, plus the Helm chart pushed as an OCI artifact.
  - `deploy-dev.yml` runs automatically after build on main.
  - `deploy-staging.yml` runs on release tags.
  - `deploy-production.yml` runs on `workflow_dispatch` only, in the **GitHub Environment `production` with required reviewers**.
- **Deploy jobs are environment-agnostic.** They read kubeconfig and the values-overlay location from Environment secrets and variables, check out the private ops repo, run `helm diff`, then `helm upgrade --install --atomic`, then smoke tests.
- **Private clusters:** use **self-hosted runners** inside the network, labelled per environment, **or** GitOps. In GitOps, CI opens a PR bumping the version in the ops repo and Argo CD or Rancher Fleet applies it. The chart and values are identical either way.
- **Versioning:** SemVer tags. The app version equals the chart `appVersion`. The CHANGELOG is maintained per release.
- Image signing with cosign comes in Phase 6.

## Consequences
Production changes are always deliberate and reviewed. The pipeline does not assume any cluster's network location.

## Alternatives considered
Auto-deploy to production on main. Forbidden by the spec. Rejected.
