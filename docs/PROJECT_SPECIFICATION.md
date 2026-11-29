# AI Platform – Self-hosted Model Hosting & Serving

**Project type:** Production-oriented AI Infrastructure Platform  
**Architecture:** Modular, Cloud-native, Kubernetes-ready  
**Development:** Local-first, GitHub-based  
**Deployment targets:** Docker Compose, Kubernetes, RKE2, Bare Metal  
**Primary language:** Python  
**Primary inference engine:** vLLM  
**Alternative engines:** SGLang, NVIDIA Triton

---

## 1. Project Vision

Build a production-grade, self-hosted AI Model Hosting & Serving Platform.

The platform must provide a centralized system for:

- Uploading and managing AI models.
- Registering model versions.
- Deploying models to GPU infrastructure.
- Managing inference engines.
- Exposing unified APIs.
- Routing inference requests to the appropriate model.
- Monitoring model and GPU performance.
- Managing users, API keys, permissions and quotas.
- Supporting multiple deployment environments and GPU clusters.

The project must be developed locally, version-controlled through GitHub, and deployable to independent infrastructure clusters without modifying application source code.

This is not a simple vLLM deployment project. It is an extensible AI infrastructure platform.

## 2. Core Architecture Principles

### 2.1 Modular architecture

Separate the platform into independent modules:

1. API Gateway
2. Model Router
3. Model Management
4. Model Registry Integration
5. Model Deployment Controller
6. Inference Runtime
7. GPU Resource Management
8. Monitoring and Observability
9. Authentication and Authorization
10. Platform Configuration

Each module must have clearly defined responsibilities and interfaces.

### 2.2 Environment independence

Never hardcode:

- Cluster IP addresses.
- GPU device identifiers.
- Storage endpoints.
- API credentials.
- Namespace names.
- Model paths.
- Infrastructure-specific configurations.

Use environment variables, configuration files, Kubernetes Secrets and Helm values.

### 2.3 Infrastructure as Code

All infrastructure deployment definitions must be version-controlled.

Support:

- Docker Compose for local development.
- Dockerfiles for application packaging.
- Helm charts for Kubernetes deployment.
- Kubernetes manifests for low-level configuration.
- GitHub Actions for CI/CD.

### 2.4 Production readiness

Prioritize:

- Reliability.
- Security.
- Observability.
- Scalability.
- Resource isolation.
- Maintainability.
- Reproducible deployments.

Avoid unnecessary abstraction and premature microservices.

## 3. Technology Stack

| Component | Technology |
|---|---|
| Backend API | Python + FastAPI |
| API Gateway | Nginx / Kong / Envoy |
| Model Router | LiteLLM / Custom Router |
| Inference Engine | vLLM |
| Alternative Runtime | SGLang / Triton |
| Model Storage | MinIO / S3 |
| Model Registry | MLflow |
| Metadata Database | PostgreSQL |
| Cache | Redis |
| Container | Docker |
| Orchestration | Kubernetes / RKE2 |
| GPU Management | NVIDIA GPU Operator |
| Metrics | Prometheus |
| Dashboard | Grafana |
| GPU Metrics | DCGM Exporter |
| Logs | Loki |
| Tracing | OpenTelemetry |
| CI/CD | GitHub Actions |

Do not deploy every technology immediately. Keep optional integrations behind interfaces and configuration.

## 4. Functional Modules

### 4.1 Model Management

Responsibilities:

- Register a model.
- Upload model artifacts.
- Import models from Hugging Face-compatible repositories.
- Manage model metadata.
- Track model versions.
- Manage model lifecycle.
- Support base models and fine-tuned models.
- Support LoRA adapters where supported by the inference runtime.

Model metadata should include:

- Model ID.
- Model name.
- Model version.
- Model architecture.
- Model type.
- Framework.
- Artifact location.
- Quantization.
- Context length.
- Required GPU memory.
- Supported inference engines.
- Creation timestamp.
- Deployment status.

### 4.2 Model Registry

Integrate with MLflow and MinIO/S3.

Responsibilities:

- Model version management.
- Artifact storage.
- Model metadata.
- Model lineage.
- Deployment approval.
- Model promotion between environments.

Separate model metadata from model artifacts.

### 4.3 Model Deployment

Provide a centralized deployment interface.

Users should be able to:

1. Select a model.
2. Select a model version.
3. Select an inference engine.
4. Select a target cluster.
5. Configure GPU resources.
6. Configure replicas.
7. Configure inference parameters.
8. Submit deployment.
9. Monitor deployment status.
10. Retrieve the resulting endpoint.

Deployment lifecycle:

PENDING → SCHEDULING → LOADING → READY

Failure states must include FAILED and TERMINATING.

The platform must distinguish between a running container and a model that has successfully loaded and is ready to serve requests.

### 4.4 Inference Runtime

Implement a common runtime interface.

Initial support:

- vLLM.
- SGLang.
- NVIDIA Triton.

Each runtime adapter should implement:

- Deployment configuration.
- Model loading.
- Health checking.
- Readiness checking.
- Runtime metrics.
- Graceful shutdown.
- Error reporting.

Do not tightly couple the platform to vLLM-specific APIs.

### 4.5 Unified API

Provide OpenAI-compatible endpoints where supported.

Initial endpoints:

- POST /v1/chat/completions
- POST /v1/completions
- POST /v1/embeddings
- GET /v1/models
- GET /health
- GET /ready

Support:

- Streaming responses.
- Non-streaming responses.
- API key authentication.
- Request validation.
- Rate limiting.
- Usage tracking.
- Request timeouts.

### 4.6 Model Router

Responsibilities:

- Resolve model aliases.
- Select the appropriate deployment.
- Route requests to healthy endpoints.
- Handle multiple replicas.
- Apply routing policies.
- Track request usage.
- Handle overload and unavailable models.

Routing policies should be extensible:

- Round robin.
- Least connections.
- Weighted routing.
- Priority-based routing.
- Health-aware routing.

Do not claim GPU-aware scheduling unless actual GPU resource telemetry is integrated.

### 4.7 GPU Resource Management

Integrate with Kubernetes GPU resources.

Monitor:

- GPU utilization.
- VRAM usage.
- GPU temperature.
- GPU power.
- GPU allocation.
- GPU availability.

Support:

- NVIDIA GPU allocation.
- Multi-GPU deployments.
- Tensor parallelism.
- Replica-based scaling.
- GPU resource limits.
- Workload isolation.

Do not assume GPU memory can be safely shared between arbitrary model processes.

### 4.8 Monitoring and Observability

Expose metrics for:

Infrastructure:
- CPU utilization.
- RAM usage.
- GPU utilization.
- GPU memory.
- Network and disk I/O.

Inference:
- Requests per second.
- Input tokens per second.
- Output tokens per second.
- Time to First Token (TTFT).
- Time Per Output Token (TPOT).
- End-to-end latency.
- Error rate.
- Request queue depth.
- KV cache utilization.

Integrate Prometheus, Grafana, DCGM Exporter, Loki and OpenTelemetry.

### 4.9 Authentication and Security

Implement:

- API key authentication.
- Role-based access control.
- User and service accounts.
- TLS.
- Secret management.
- Kubernetes Network Policies.
- Audit logs.
- Request rate limiting.

Never commit secrets to GitHub.

## 5. Repository Structure

Use a clean, modular monorepo structure.

```text
ai-platform/
│
├── README.md
├── LICENSE
├── CONTRIBUTING.md
├── CHANGELOG.md
├── Makefile
├── pyproject.toml
├── .env.example
├── .gitignore
│
├── docs/
│   ├── architecture/
│   │   ├── overview.md
│   │   ├── system-design.md
│   │   ├── component-design.md
│   │   ├── data-flow.md
│   │   ├── deployment-architecture.md
│   │   └── diagrams/
│   │
│   ├── adr/
│   ├── api/
│   ├── deployment/
│   ├── operations/
│   └── development/
│
├── src/
│   └── ai_platform/
│       ├── api/
│       ├── core/
│       ├── config/
│       ├── gateway/
│       ├── router/
│       ├── models/
│       ├── registry/
│       ├── deployment/
│       ├── runtimes/
│       │   ├── base.py
│       │   ├── vllm/
│       │   ├── sglang/
│       │   └── triton/
│       ├── gpu/
│       ├── monitoring/
│       ├── security/
│       ├── database/
│       └── workers/
│
├── configs/
│   ├── development/
│   ├── staging/
│   └── production/
│
├── deploy/
│   ├── docker/
│   ├── compose/
│   ├── kubernetes/
│   └── helm/
│
├── scripts/
│   ├── setup.sh
│   ├── dev.sh
│   ├── lint.sh
│   └── deploy.sh
│
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── e2e/
│   └── load/
│
├── .github/
│   └── workflows/
│
└── examples/
    ├── model-registration/
    ├── model-deployment/
    └── inference-client/
```

Claude may refine this structure when necessary, but must document architectural reasons for significant changes.

## 6. Deployment Architecture

### Local Development

A developer must be able to start the platform without a Kubernetes cluster.

Use Docker Compose for:

- FastAPI backend.
- PostgreSQL.
- Redis.
- MinIO.
- MLflow.
- Prometheus.
- Grafana.

Inference runtime should be optional because not every developer machine has an NVIDIA GPU.

Provide mock inference mode for development and testing.

### Kubernetes Deployment

Support independent clusters.

Each cluster must have its own configuration:

```text
deploy/
└── helm/
    └── ai-platform/
        ├── Chart.yaml
        ├── values.yaml
        ├── values-dev.yaml
        ├── values-staging.yaml
        ├── values-production.yaml
        └── templates/
```

Provide configuration for:

- API service.
- Model router.
- Deployment controller.
- Inference workloads.
- Ingress.
- GPU resources.
- Storage.
- Secrets.
- Monitoring.

### Multi-cluster architecture

The management plane should be logically separated from cluster execution.

```text
             CENTRAL MANAGEMENT PLANE
                       |
                 Deployment API
                       |
                Cluster Registry
                       |
          +------------+------------+
          |            |            |
          v            v            v
       Cluster A    Cluster B    Cluster C
          |            |            |
        GPU Pool     GPU Pool     GPU Pool
          |            |            |
        Models       Models       Models
```

Use a cluster adapter abstraction.

The first implementation can support one Kubernetes cluster. Multi-cluster deployment should be introduced through a well-defined interface rather than building a complex distributed control plane prematurely.

## 7. API Design

Use versioned REST APIs.

Initial management endpoints:

```http
POST   /api/v1/models
GET    /api/v1/models
GET    /api/v1/models/{model_id}
DELETE /api/v1/models/{model_id}

POST   /api/v1/deployments
GET    /api/v1/deployments
GET    /api/v1/deployments/{deployment_id}
DELETE /api/v1/deployments/{deployment_id}

GET    /api/v1/clusters
GET    /api/v1/clusters/{cluster_id}

GET    /api/v1/gpu/resources
GET    /api/v1/metrics
```

Inference endpoints:

```http
POST /v1/chat/completions
POST /v1/completions
POST /v1/embeddings
GET  /v1/models
```

Document request schemas, response schemas, authentication and error codes using OpenAPI.

## 8. CI/CD

GitHub Actions should perform:

1. Python linting.
2. Type checking.
3. Unit testing.
4. Integration testing.
5. Docker image build.
6. Container security scanning.
7. Helm linting.
8. Kubernetes manifest validation.
9. Image publishing.
10. Deployment workflow.

Do not automatically deploy to production from every commit.

Use separate development, staging and production deployment workflows.

## 9. Testing Strategy

Testing must cover:

- Unit tests for business logic.
- Runtime adapter tests.
- API integration tests.
- Database integration tests.
- Model registry integration.
- Deployment controller tests.
- Mock GPU tests.
- Kubernetes deployment tests.
- Inference load tests.
- Failure recovery tests.

Local development must not require physical GPUs to execute the core test suite.

## 10. Implementation Roadmap

### Phase 1 – Foundation

- Establish repository.
- Define architecture.
- Create development environment.
- Implement configuration management.
- Create FastAPI application.
- Set up PostgreSQL.
- Add basic unit tests.

### Phase 2 – Model Management

- Model metadata.
- MinIO integration.
- MLflow integration.
- Model version management.
- Model registration APIs.

### Phase 3 – Inference Serving

- vLLM adapter.
- Model deployment interface.
- OpenAI-compatible API.
- Model routing.
- Streaming inference.
- Health checks.

### Phase 4 – Kubernetes Integration

- Docker images.
- Helm charts.
- Kubernetes deployment.
- NVIDIA GPU integration.
- Cluster configuration.
- Resource allocation.

### Phase 5 – Observability and Security

- Prometheus.
- Grafana.
- DCGM Exporter.
- Loki.
- API keys.
- RBAC.
- Audit logs.

### Phase 6 – Production Hardening

- High availability.
- Rolling deployments.
- Canary deployment.
- Autoscaling.
- Load testing.
- Recovery procedures.
- Multi-cluster support.

## 11. Engineering Requirements

Claude must follow these rules:

1. Do not generate the entire project as one large source file.
2. Implement modular, maintainable code.
3. Use Python type hints.
4. Use Pydantic for configuration and data validation.
5. Use structured logging.
6. Use dependency injection where appropriate.
7. Separate business logic from infrastructure adapters.
8. Use asynchronous processing where beneficial.
9. Add tests for every important module.
10. Provide meaningful error handling.
11. Document every external integration.
12. Never hardcode environment-specific configuration.
13. Never commit secrets.
14. Keep Docker and Kubernetes configurations reproducible.
15. Avoid unnecessary microservices.
16. Avoid implementing features that cannot be tested.
17. Record significant architecture decisions in ADR documents.

## 12. Definition of Done

The first usable release must satisfy:

- Repository can be cloned and initialized locally.
- Docker Compose starts the management services.
- Database migrations work.
- A model can be registered.
- Model artifacts can be stored in MinIO.
- A model can be deployed using vLLM on a supported GPU cluster.
- The platform returns a usable inference endpoint.
- OpenAI-compatible requests work.
- Model health and GPU metrics are observable.
- Deployment configuration is reproducible.
- CI pipeline passes.
- Documentation explains how to deploy to a new cluster.

The project must be usable before implementing advanced multi-cluster scheduling.

---

## 13. Instructions to Claude

Act as a Principal AI Platform Architect and Senior Python Infrastructure Engineer.

First analyze this entire specification and produce a complete technical design.

Do not immediately generate all source code.

Work in the following order:

**Step 1:** Architecture review and gap analysis.

**Step 2:** Finalize architecture diagrams using Mermaid and document component relationships.

**Step 3:** Define repository structure and module boundaries.

**Step 4:** Create ADR documents for important technology decisions.

**Step 5:** Define database schema and API contracts.

**Step 6:** Define local development environment and Docker Compose.

**Step 7:** Implement the platform incrementally, module by module.

**Step 8:** Implement tests and CI/CD.

**Step 9:** Implement Kubernetes and Helm deployment.

**Step 10:** Validate the complete system using a real inference runtime and GPU cluster.

At the end of every phase:

- List files created or modified.
- Explain implemented functionality.
- Show commands to run.
- Show test results.
- Identify unresolved issues.
- Wait for review before moving into the next major phase.

Prioritize a working, testable and maintainable platform over generating a large amount of code.

The final result must be a professional GitHub repository that can be cloned, configured and deployed to independent GPU clusters without modifying the application source code.