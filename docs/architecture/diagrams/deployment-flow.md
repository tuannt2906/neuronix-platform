# Deployment Flows

Two different "deployments" exist. Both are shown below:

- **A. Delivering the platform** is code moving from a laptop to a cluster.
- **B. Deploying a model** is a workload moving onto a GPU cluster. Its sequence is in [`sequences.md`](sequences.md) §2.

## A1. CI/CD pipeline (code → image → cluster)

```mermaid
flowchart LR
    dev["Local dev<br/>make check"] -->|"git push / PR"| gh["GitHub"]

    subgraph ci["ci.yml (every PR + main)"]
        lint["ruff + mypy + import-linter"]
        unit["pytest unit"]
        integ["pytest integration<br/>(testcontainers: Postgres, Redis, MinIO)"]
        helm["helm lint + kubeconform"]
        e2e["e2e on kind<br/>(mock runtime, fake GPU)"]
    end

    subgraph build["build.yml (main + tags)"]
        img["docker buildx<br/>(multi-stage, non-root)"]
        scan["Trivy scan + SBOM"]
        push["push GHCR<br/>:sha, :semver"]
        chart["package + push Helm chart (OCI)"]
    end

    gh --> lint --> unit --> integ
    gh --> helm --> e2e
    integ --> img
    e2e --> img
    img --> scan --> push --> chart

    subgraph cd["deploy-*.yml (GitHub Environments)"]
        ddev["deploy dev<br/>auto on main"]
        dstg["deploy staging<br/>on release tag"]
        dprod["deploy production<br/>manual dispatch + required reviewers"]
    end

    chart --> ddev
    chart --> dstg
    dstg -->|"smoke + load test pass"| dprod
```

## A2. What a deploy job does (environment-agnostic)

```mermaid
flowchart TB
    start["workflow_dispatch / tag<br/>inputs: environment, version"] --> env["GitHub Environment<br/>secrets: KUBECONFIG, values overlay ref"]
    env --> fetch["checkout private ops repo<br/>(values-ENV.yaml, cluster profiles)"]
    fetch --> diff["helm diff upgrade (preview)"]
    diff --> hook["pre-upgrade hook Job: neuronix db upgrade"]
    hook --> up["helm upgrade --install --atomic --wait"]
    up --> smoke["smoke test: /health, /ready,<br/>/v1/models, mock deployment READY"]
    smoke -->|"fail"| rb["helm rollback"]
    smoke -->|"pass"| done["record release + annotate Grafana"]
```

A GitOps alternative uses Argo CD or Rancher Fleet. CI stops after pushing the image and chart and opens a PR that bumps the version in the ops repo. The chart and values are identical either way (ADR-0015).

## A3. Model promotion between environments (Phase 6)

```mermaid
flowchart LR
    v["model_version (ready)"] --> dev["deploy to dev cluster"]
    dev --> eval["evaluation / smoke results attached"]
    eval --> appr{"approval for staging?"}
    appr -->|"approved (project-admin)"| stg["deploy to staging"]
    stg --> appr2{"approval for production?"}
    appr2 -->|"approved (platform-admin)"| prod["deploy to production<br/>canary via weighted alias"]
    prod --> full["shift alias weight 100%"]
```
