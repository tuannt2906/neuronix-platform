# Repository Structure & Module Boundaries

**Status:** Accepted (Phase 0, 2026-11-29)

## 1. Deviations from spec §5 and why

| Change | Reason |
|---|---|
| The repo root is `neuronix-platform/` and the package is `src/neuronix/` instead of `ai_platform` | It matches the repository name. A generic `ai_platform` name risks collisions on PyPI and in imports. |
| `gateway/` means the **inference gateway application** (`/v1`). The edge proxy is infrastructure in `deploy/` | Auth and rate limiting have a single owner (ADR-0004, ADR-0005). |
| New `clusters/` module | The spec requires a cluster adapter abstraction but gives it no home. |
| New `bootstrap/` module | One composition root and the CLI entrypoints for the process roles (ADR-0002). |
| `workers/` holds the loops, while the reconciler logic lives in `deployment/` | Business logic stays separate from execution plumbing. |
| Each module uses `domain.py`, `ports.py`, `service.py` and `adapters/` | Ports and adapters make every module testable in isolation (spec §11.7). |
| Added `deploy/helm/neuronix-workload-cluster/` | Prepares a GPU cluster to receive workloads. This is separate from installing the platform. |
| Added `configs/clusters/` (examples only) | A schema-validated cluster profile per cluster. The real values live outside the repo. |
| Added `deploy/observability/` | Dashboards, alert rules and scrape config as code, shared by Compose and Helm. |
| Spec's `scripts/*.sh` are kept, with `Makefile` as the front door | Scripts run on Linux, macOS and WSL2 (see `development/local-environment.md`). |

## 2. Tree

This is the **target** layout. Phase 1 implements `core`, `config`, `clusters/profile.py`, `database`, `workers`, `monitoring`, the `api` and `gateway` skeletons, `bootstrap`, the Docker image and the core Compose file; everything else arrives with its phase (see the [roadmap](../roadmap.md)).

```text
neuronix-platform/
├── README.md                     # what, quickstart, links
├── LICENSE · CONTRIBUTING.md · CHANGELOG.md · SECURITY.md
├── Makefile                      # single entry: setup, up, down, test, lint, kind-up, e2e …
├── pyproject.toml · uv.lock      # deps, ruff, mypy, pytest, import-linter config
├── .env.example                  # local-only vars, no real secrets
├── .gitignore · .gitattributes   # LF for *.sh, *.py, *.yaml
├── .pre-commit-config.yaml       # ruff, mypy (fast), gitleaks, end-of-file
│
├── docs/
│   ├── PROJECT_SPECIFICATION.md · architecture_diagram.png   # original inputs
│   ├── roadmap.md
│   ├── architecture/             # overview, gap analysis, component design, data model, diagrams/
│   ├── adr/                      # 0001-… ADRs + README index
│   ├── api/                      # contracts.md + generated OpenAPI JSON
│   ├── deployment/               # cluster-adapter.md, install guide, new-cluster runbook
│   ├── operations/               # runbooks: backup/restore, incident, rotate keys
│   └── development/              # local-environment.md, testing.md, coding standards
│
├── src/neuronix/
│   ├── __init__.py · __main__.py
│   ├── bootstrap/                # cli.py (Typer), container.py (composition root per role)
│   ├── config/                   # settings.py, secrets.py (SecretProvider) — leaf module, no profile parsing
│   ├── core/                     # ids.py, errors.py, clock.py, logging.py, context.py, pagination.py
│   ├── database/                 # engine.py, uow.py, orm/, repositories/, migrations/ (alembic)
│   ├── api/                      # app.py, routers/{models,deployments,clusters,gpu,keys,usage,audit}.py, schemas/, errors.py
│   ├── gateway/                  # app.py, routes/{chat,completions,embeddings,models,health}.py, proxy.py, streaming.py, usage.py
│   ├── router/                   # domain.py (EndpointState), policies/{round_robin,least_conn,weighted,priority}.py, health.py (circuit breaker), registry.py
│   ├── models/                   # domain.py, ports.py, service.py, upload.py, hub_import.py
│   ├── registry/                 # ports.py, adapters/{s3,memory,mlflow,null}.py
│   ├── deployment/               # domain.py (states, next_state), ports.py, service.py, reconciler.py, endpoints.py
│   ├── runtimes/                 # base.py (RuntimeAdapter, WorkloadSpec), registry.py, vllm/, sglang/, triton/, mock/
│   │   └── mock/                 # adapter.py + server.py (the mock-runtime ASGI app)
│   ├── clusters/                 # ports.py (ClusterAdapter), profile.py (ClusterProfile schema + loader, sole owner), factory.py
│   │   └── adapters/             # kubernetes/{adapter,render,observe,inventory}.py, docker/, fake/
│   ├── gpu/                      # domain.py (GpuClass, fit), service.py, metrics/{prometheus,none}.py
│   ├── security/                 # principals.py, api_keys.py, rbac.py, quota.py, audit.py, authn/{api_key,oidc}.py
│   ├── monitoring/               # metrics.py, middleware.py (request id, metrics), ops.py (/health /ready /metrics), tracing.py (Phase 5)
│   └── workers/                  # main.py, leader.py, job_queue.py, handlers/, loops/{reconcile,usage,inventory}.py
│
├── configs/
│   ├── base.yaml                 # defaults shared by all environments
│   ├── development.yaml · test.yaml · staging.example.yaml · production.example.yaml
│   └── clusters/
│       ├── schema.json           # generated from ClusterProfile (CI-checked)
│       ├── local-docker.yaml     # local dev profile (no secrets)
│       ├── local-kind.yaml       # kind e2e profile
│       └── examples/rke2-a100.example.yaml
│
├── deploy/
│   ├── docker/
│   │   ├── Dockerfile            # one multi-stage image, all roles; non-root
│   │   └── Dockerfile.model-fetcher   # tiny init image (or reuse main image)
│   ├── compose/
│   │   ├── compose.yaml          # core: postgres, redis, minio, api, gateway, worker, mock-runtime
│   │   ├── compose.registry.yaml # + mlflow
│   │   ├── compose.observability.yaml  # + prometheus, grafana, loki, alloy, otel-collector
│   │   └── compose.gpu.yaml      # + real vLLM (NVIDIA hosts only)
│   ├── helm/
│   │   ├── neuronix/             # platform chart
│   │   │   ├── Chart.yaml · values.yaml · values.schema.json
│   │   │   ├── values-dev.yaml · values-staging.yaml · values-production.yaml   # placeholders only
│   │   │   └── templates/        # api, gateway, worker, migration-job, configmap, secrets refs,
│   │   │                         # ingress.yaml | httproute.yaml, hpa, pdb, networkpolicy, servicemonitor, rbac
│   │   └── neuronix-workload-cluster/   # namespace, SA+RBAC for controller, netpol, storage, servicemonitor
│   ├── kubernetes/
│   │   ├── kind/                 # kind config, fake-gpu patch script
│   │   └── examples/             # raw manifests for reference / debugging only
│   └── observability/
│       ├── prometheus/           # scrape configs, recording + alert rules
│       ├── grafana/dashboards/   # platform, inference, gpu, deployments (JSON)
│       └── alloy/ · otel-collector/
│
├── scripts/                      # setup.sh, dev.sh, lint.sh, deploy.sh, kind-fake-gpu.sh, wait-for.sh
├── tests/
│   ├── conftest.py · factories.py · fakes/       # shared fakes: FakeUnitOfWork, FakeClusterAdapter …
│   ├── unit/<module>/            # no network, no docker; < 30 s total
│   ├── contract/                 # same suite run against each adapter implementation
│   ├── integration/              # testcontainers: Postgres, Redis, MinIO, MLflow; docker adapter
│   ├── e2e/                      # kind + Helm + mock runtime; full deploy → infer → delete
│   ├── load/                     # locust scenarios (streaming TTFT/TPOT)
│   └── gpu/                      # marked @pytest.mark.gpu; only on real GPU runners/clusters
├── .github/
│   ├── workflows/                # ci.yml, build.yml, e2e.yml, deploy-dev.yml, deploy-staging.yml, deploy-production.yml, release.yml
│   ├── CODEOWNERS · dependabot.yml · pull_request_template.md
└── examples/
    ├── model-registration/       # CLI + curl + python upload examples
    ├── model-deployment/         # deployment JSON for mock, vllm, embedding
    └── inference-client/         # openai SDK streaming example
```

## 3. Boundary rules (enforced in CI by `import-linter`)

1. `*/domain.py` must not import `fastapi`, `sqlalchemy`, `httpx`, `kubernetes*`, `boto*`, `redis` or `mlflow`.
2. `api` and `gateway` must not import `*/adapters/*` or `database.orm`. They go through services.
3. Only `bootstrap` imports adapter implementations. Everything else depends on `ports`.
4. `router` must not import `deployment`, `models` or `clusters`. It receives an `EndpointRegistry`.
5. `runtimes` must not import `clusters`. `clusters` may import the `runtimes.base` types only.
6. `tests/unit` must not need network, Docker or GPU. CI runs them with networking disabled.

## 4. One image, many roles

```text
docker run ghcr.io/<org>/neuronix:<ver> api            # management API
docker run ghcr.io/<org>/neuronix:<ver> gateway        # inference API
docker run ghcr.io/<org>/neuronix:<ver> worker         # controller + jobs
docker run ghcr.io/<org>/neuronix:<ver> mock-runtime   # fake engine
docker run ghcr.io/<org>/neuronix:<ver> db upgrade     # migrations
```

`<org>` is a placeholder. The registry and organisation come from configuration (`image.repository` in the Helm values, `NEURONIX_IMAGE` in Compose).
