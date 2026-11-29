# Neuronix Platform

A self-hosted platform for hosting and serving AI models. It registers models, stores their artifacts in S3/MinIO, deploys them with vLLM, SGLang or Triton onto Kubernetes/RKE2 GPU clusters, and serves them through a single OpenAI-compatible API. Moving to a new cluster takes configuration only.

> Tiếng Việt: xem [README.vi.md](README.vi.md). Architecture and API documents are in English.

**Status: Phase 1 (Foundation) implemented, awaiting review.** The management API and the inference gateway are skeletons (health, readiness, metrics, error handling); model management starts in Phase 2. See the [roadmap](docs/roadmap.md).

## Quickstart (Linux, macOS or Windows with WSL2)

```bash
make setup        # checks tools, installs dependencies, creates .env
make check        # lint + architecture boundaries + mypy + unit tests (no Docker, no GPU)
make up           # builds the image and starts postgres, redis, s3, migrate, api, gateway, worker

curl localhost:8000/health        # management API
curl localhost:8080/health        # inference gateway
curl localhost:8000/ready         # dependencies reachable?
curl localhost:8080/v1/models     # {"object":"list","data":[]} until Phase 3
make down
```

Windows: use Docker Desktop with the WSL2 backend and clone into the WSL filesystem. Details in [docs/development/local-environment.md](docs/development/local-environment.md).

Other targets: `make help`. Integration tests (need Docker): `make test-integration`.

## Layout

```text
src/neuronix/   one Python package, one image, several process roles (api, gateway, worker)
configs/        layered configuration and cluster profiles (placeholders only, no secrets)
deploy/         Dockerfile and Docker Compose (Helm charts arrive in Phase 4)
tests/          unit (no network), integration (testcontainers), contract, e2e (later)
docs/           architecture, ADRs, API contracts, deployment and development guides
```

## Design documents

| Topic | Document |
|---|---|
| Architecture review and gaps | [docs/architecture/review-and-gap-analysis.md](docs/architecture/review-and-gap-analysis.md) |
| Final architecture and technology decisions | [docs/architecture/overview.md](docs/architecture/overview.md) |
| Component responsibilities and interfaces | [docs/architecture/component-design.md](docs/architecture/component-design.md) |
| Diagrams (context, data flow, deployment flow, sequences, state machine, multi-cluster) | [docs/architecture/diagrams/](docs/architecture/diagrams/) |
| Data model | [docs/architecture/data-model.md](docs/architecture/data-model.md) |
| API contracts | [docs/api/contracts.md](docs/api/contracts.md) |
| Repository structure | [docs/architecture/repository-structure.md](docs/architecture/repository-structure.md) |
| Local development without a GPU | [docs/development/local-environment.md](docs/development/local-environment.md) |
| Testing strategy and commands | [docs/development/testing.md](docs/development/testing.md) |
| Cluster adapter and multi-cluster deployment | [docs/deployment/cluster-adapter.md](docs/deployment/cluster-adapter.md) |
| Architecture Decision Records | [docs/adr/](docs/adr/README.md) |
| Implementation roadmap | [docs/roadmap.md](docs/roadmap.md) |
| Open questions and decisions | [docs/architecture/open-questions.md](docs/architecture/open-questions.md) |

## License

Apache-2.0. See [LICENSE](LICENSE).
