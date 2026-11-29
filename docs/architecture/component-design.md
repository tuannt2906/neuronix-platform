# Component Design

**Status:** Accepted. Interfaces are contracts; where code exists (Phase 1: `core`, `config`, `clusters/profile.py`, `database`, `workers`, `monitoring`, `api`/`gateway` skeletons, `bootstrap`) it follows them, and any difference is called out in the module section.

Every module is described with the same four fields: **Responsibility**, **Interface**, **Dependencies** and **Isolated testing**. The interface snippets are *contracts*, written as Python `Protocol`s and Pydantic shapes. They are not implementations. Names here are canonical and are reused across all documents.

## 0. Layering rules

```text
api / gateway / workers (entrypoints, HTTP, loops)
        │ call
        ▼
<module>/service.py        application services (use cases, transactions)
        │ use
        ▼
<module>/domain.py         pure entities, value objects, state machines (no I/O)
        ▲ implemented by
<module>/ports.py          Protocols the service depends on
        ▲
<module>/adapters/*.py     infrastructure (SQLAlchemy, S3, K8s, httpx, MLflow)
```

- `domain.py` imports nothing from FastAPI, SQLAlchemy, httpx or kubernetes. This is enforced with `import-linter` contracts in CI.
- Modules talk to each other through **service interfaces** or **ports**, never through each other's adapters or ORM models.
- Wiring happens in exactly one place per process: `neuronix/bootstrap/container.py`, an explicit composition root built from `Settings`. FastAPI `Depends` pulls from that container. There is no DI framework (ADR-0002).
- **Errors.** Domain errors derive from `neuronix.core.errors.PlatformError`. Each error has a stable `code`, such as `model_not_found` or `deployment_conflict`. The HTTP layer maps them to RFC 9457 problem+json on `/api/v1`, and to the OpenAI error shape on `/v1`.

---

## 1. `config` — Platform configuration

- **Responsibility.** Load, validate and expose typed settings. It resolves secret **references** into values at startup or when first used. It only says *where* cluster profiles are (`ClusterSourceSettings`). It does **not** parse them, because the `ClusterProfile` schema and loader belong to `clusters/profile.py`. This keeps `config` a leaf module.
- **Interface.**
  ```python
  class Settings(BaseSettings):                    # pydantic-settings
      env: Literal["development", "staging", "production", "test"]
      database: DatabaseSettings                   # dsn_ref: SecretRef, pool sizes
      redis: RedisSettings                         # url_ref: SecretRef
      storage: ObjectStorageSettings               # endpoint_url, bucket, credential refs (used from Phase 2)
      api: ApiSettings                             # host, port, docs_enabled
      gateway: GatewaySettings                     # host, port, docs_enabled (timeouts, limits: Phase 3)
      worker: WorkerSettings                       # metrics port, job queue and leader election knobs
      clusters: ClusterSourceSettings              # where profiles live; parsing is in clusters/profile.py
      observability: ObservabilitySettings         # log level and format, readiness timeout
      # added with the phase that needs them: registry (2), controller timeouts (3), security (2/5)

  def load_settings(**overrides) -> Settings: ...  # defaults → base.yaml → NEURONIX_CONFIG_FILE → env → *_FILE
  def unknown_env_vars(environ) -> list[str]: ...  # misspelled NEURONIX__* variables are an error

  class SecretProvider(Protocol):
      async def resolve(self, ref: str) -> SecretStr: ...   # EnvFileSecretProvider: env:// and file://

  # SecretRef schemes: env://NAME, file:///path, k8s-secret://ns/name#key (needs a cluster-aware provider)
  ```
- **Dependencies.** `core` only.
- **Isolated testing.** Unit tests feed YAML, env and files through `tmp_path` and `monkeypatch`. Property tests check that precedence is honoured. A test asserts that `Settings` contains no default hostnames or IPs other than `localhost`, on an allowlist.

## 2. `core` — Shared kernel

- **Responsibility.** Prefixed ULID identifiers, `Clock`, the `PlatformError` hierarchy (each error has a stable `code` and its HTTP `http_status`), structured logging setup, request context (request ID, principal), cursor pagination primitives and readiness-check primitives (`run_readiness`).
- **Interface.** `Clock.now() -> datetime`, `new_id(prefix) -> str`, `get_logger(name)`, `request_context(request_id)` (contextvar, also bound into log lines), `run_readiness(checks) -> ReadinessReport`.
- **Dependencies.** `structlog` and `pydantic` only; imports no other `neuronix` module.
- **Isolated testing.** Pure unit tests. `FrozenClock` is provided for other modules' tests.

## 3. `database` — Persistence infrastructure

- **Responsibility.** Async engine and session factory, a Unit of Work, Alembic migrations, the ORM mappings, and shared repository base classes. It does **not** contain business rules.
- **Interface.**
  ```python
  class UnitOfWork(Protocol):
      models: ModelRepository
      deployments: DeploymentRepository
      clusters: ClusterRepository
      api_keys: ApiKeyRepository
      audit: AuditRepository
      jobs: JobRepository

      async def commit(self) -> None: ...
      async def rollback(self) -> None: ...
  ```
  Each `*Repository` Protocol is declared in its owning module's `ports.py`. `database/` provides the SQLAlchemy implementations.
- **Dependencies.** `config`, `core`.
- **Isolated testing.** Integration tests against real Postgres through testcontainers. `alembic upgrade head`, then `downgrade -1`, then `upgrade` runs in CI. An in-memory `FakeUnitOfWork` is provided for service unit tests.

## 4. `models` — Model management

- **Responsibility.** Model and version metadata, the lifecycle (`registering → ready → archived`, and `failed`), aliases, the upload workflow (init, presign, finalize), and the HF import request. It validates metadata such as engine compatibility and context length.
- **Interface.**
  ```python
  class ModelService:
      async def create_model(self, cmd: CreateModel, actor: Principal) -> Model
      async def create_version(self, model_id: ModelId, cmd: CreateVersion, actor) -> ModelVersion
      async def init_upload(self, version_id, files: list[FileManifest]) -> UploadSession   # presigned multipart URLs
      async def finalize_upload(self, version_id, upload_id) -> ModelVersion               # verify sizes + sha256
      async def import_from_hub(self, version_id, cmd: HubImport) -> JobRef               # enqueues worker job
      async def archive(self, model_id | version_id, actor) -> None                       # 409 if deployed
      async def resolve_alias(self, name: str, project_id) -> AliasTarget   # management API / validation only; the hot path uses router
  ```
- **Dependencies.** `registry` ports (`ArtifactStore`, `RegistryBackend`), the UoW, and `security.Authorizer`.
- **Isolated testing.** Unit tests use `FakeUnitOfWork`, `InMemoryArtifactStore` and `NullRegistryBackend`. API tests use FastAPI `TestClient` with fakes.

## 5. `registry` — Artifact storage and registry integration

- **Responsibility.** Abstract the object storage and the external model registry. **It never stores platform state that Postgres owns.**
- **Interface.**
  ```python
  class ArtifactStore(Protocol):
      async def presign_multipart(self, key: str, parts: int, ttl: timedelta) -> PresignedUpload
      async def complete_multipart(self, upload: PresignedUpload, etags: list[str]) -> None
      async def stat(self, key: str) -> ObjectInfo | None
      async def list(self, prefix: str) -> AsyncIterator[ObjectInfo]
      async def put_stream(self, key: str, stream: AsyncIterator[bytes]) -> ObjectInfo     # used by HF import job
      def uri(self, key: str) -> str                                                     # s3://bucket/key

  class RegistryBackend(Protocol):          # "none" | "mlflow"
      async def on_version_registered(self, version: ModelVersion) -> RegistryRef | None
      async def on_version_promoted(self, version: ModelVersion, env: str) -> None
      async def on_version_archived(self, version: ModelVersion) -> None
  ```
  Artifact key layout: `models/{project}/{model_name}/{version}/...`. Artifacts are **immutable** once the upload is finalized.
- **Dependencies.** `config`. The adapters are an S3 client (`aioboto3`, verify in Phase 2) and the MLflow REST client.
- **Isolated testing.** Contract tests run the same suite against `InMemoryArtifactStore` and MinIO (testcontainers), and against `NullRegistryBackend` and an MLflow container. MLflow failures must never fail the primary write. They are retried through the job queue.

## 6. `runtimes` — Inference runtime adapters

- **Responsibility.** Translate "run model version V with engine E and parameters P" into an **engine-agnostic `WorkloadSpec`**. Interpret engine-specific health, readiness and metrics. It knows nothing about Kubernetes.
- **Interface.**
  ```python
  class RuntimeAdapter(Protocol):
      engine: EngineName                           # "vllm" | "sglang" | "triton" | "mock"
      params_model: type[BaseModel]                # e.g. VllmParams (strict, extra="forbid")
      def capabilities(self) -> RuntimeCapabilities   # tasks, lora, tensor_parallel, streaming, usage_in_stream
      def validate(self, version: ModelVersion, params: BaseModel, resources: ResourceRequest) -> list[ValidationIssue]
      def build_workload(self, req: WorkloadRequest) -> WorkloadSpec
      async def check_serving(self, base_url: str, served_name: str) -> ServingCheck   # model actually loaded?
      def metric_mapping(self) -> RuntimeMetricMap  # engine metric names → platform names (TTFT, KV cache…)

  class WorkloadSpec(BaseModel):                   # consumed by ClusterAdapter
      name: str; labels: dict[str, str]
      image: ImageRef                              # repository + tag; registry resolved per cluster
      command: list[str]; args: list[str]; env: list[EnvVar]
      ports: list[PortSpec]                        # http, metrics
      resources: ResourceSpec                      # gpu_count, gpu_class, cpu, memory, shm_size
      model_source: ModelSource                    # artifact URI + local mount path
      probes: ProbeSet                             # startup / readiness / liveness: path, port, timings
      termination_grace_seconds: int
      replicas: int
  ```
  The readiness contract has three steps:
  1. The container is running.
  2. The engine's readiness endpoint passes. This is the K8s readiness probe.
  3. `check_serving` passes. It confirms that `/v1/models` lists `served_name` and, optionally, runs a one-token generation.

  Only after step 3 does the deployment become `READY`.
- **Dependencies.** `models` domain types only.
- **Isolated testing.** Golden-file tests compare `build_workload` output (as YAML) for each engine. `check_serving` is tested against `respx`-mocked HTTP. The `mock` runtime gets a real-process test.

## 7. `clusters` — Cluster adapters and profiles

- **Responsibility.** Know *where and how* to run a `WorkloadSpec` on a specific cluster type, using a `ClusterProfile`. It also observes the actual state, discovers endpoints and reports GPU inventory. Full design: [`docs/deployment/cluster-adapter.md`](../deployment/cluster-adapter.md).
- **Interface.**
  ```python
  class ClusterAdapter(Protocol):
      kind: str                                     # "kubernetes" | "docker" | "fake"
      async def check_connectivity(self) -> ClusterHealth
      async def apply(self, spec: WorkloadSpec, ref: WorkloadRef) -> ApplyResult        # idempotent
      async def observe(self, ref: WorkloadRef) -> WorkloadObservation                  # replicas, phases, reasons
      async def endpoints(self, ref: WorkloadRef) -> list[EndpointAddress]
      async def delete(self, ref: WorkloadRef) -> DeleteResult                          # idempotent
      async def gpu_inventory(self) -> GpuInventory
      async def list_managed(self) -> list[WorkloadRef]                                 # for orphan cleanup

  class ClusterAdapterFactory(Protocol):
      def for_cluster(self, profile: ClusterProfile) -> ClusterAdapter
  ```
- **Dependencies.** `config` (profiles, secret refs) and `runtimes` (the `WorkloadSpec` type).
- **Isolated testing.**
  - `FakeClusterAdapter` is a scriptable state machine. It can simulate Pending, ImagePullBackOff, OOMKilled and so on.
  - The `kubernetes` adapter gets golden tests on its rendered manifests and integration tests against kind.
  - The `docker` adapter gets integration tests against the local Docker engine.
  - One shared **contract test suite** runs against every adapter.

## 8. `deployment` — Deployment management and controller

- **Responsibility.** Accept deployment intents (desired state), validate them, persist them, and **reconcile** them. The deployment state machine is owned here.
- **State machine** (diagram: [`diagrams/deployment-state-machine.md`](diagrams/deployment-state-machine.md)):

  | State | Meaning | Exit condition |
  |---|---|---|
  | `PENDING` | Accepted and persisted. Not yet applied. | Validation and fit OK and applied → `SCHEDULING`. Invalid → `FAILED`. |
  | `SCHEDULING` | Applied. Pods not yet running: unscheduled, pulling images or fetching weights. | Main container running → `LOADING`. Timeout or unschedulable → `FAILED`. |
  | `LOADING` | Engine process up, model loading, not ready. | `min_ready` replicas pass the readiness probe **and** `check_serving` → `READY`. Timeout or crash loop → `FAILED`. |
  | `READY` | Serving. Endpoints published to the router. | Ready replicas below `min_ready` → `DEGRADED`. Delete → `TERMINATING`. |
  | `DEGRADED` | Was ready, now below `min_ready`, but at least one replica still serves. | Recovered → `READY`. Zero ready for longer than the grace period → `FAILED`. |
  | `FAILED` | Terminal for this revision. Has a `reason_code`, such as `Unschedulable`, `ImagePullError`, `OOMKilled`, `LoadTimeout`, `CrashLoop` or `InvalidSpec`. | Updated spec (new revision) → `PENDING`. Delete → `TERMINATING`. |
  | `TERMINATING` | Draining from the router, then the workload is deleted. | The adapter confirms deletion → `TERMINATED`. |
  | `TERMINATED` | Final. Kept for history. | — |

  `DEGRADED` and `TERMINATED` extend the spec's list. `DEGRADED` separates "partly serving" from "failed", which matters for alerting and routing. `TERMINATED` keeps deleted deployments as history instead of removing the row. Both follow from the reconciliation model (G1).
- **Interface.**
  ```python
  class DeploymentService:                          # used by api
      async def create(self, cmd: CreateDeployment, actor, idempotency_key: str | None) -> Deployment
      async def update(self, id, patch: UpdateDeployment, actor) -> Deployment    # bumps generation
      async def delete(self, id, actor) -> Deployment                             # → TERMINATING
      async def get(self, id) -> DeploymentView                                   # state, reason, endpoints, events

  class DeploymentReconciler:                       # runs in worker (leader only)
      async def reconcile(self, deployment_id: DeploymentId) -> ReconcileOutcome
      async def resync_all(self) -> None            # periodic + on NOTIFY
  ```
  `reconcile` is **idempotent**. It compares `generation` with `observed_generation`, calls `RuntimeAdapter.build_workload` and then `ClusterAdapter.apply`, observes, applies a state transition (pure function `next_state(current, observation, timeouts, now) -> Transition`), writes `deployment_events`, and publishes or withdraws endpoints.
- **Dependencies.** `runtimes`, `clusters`, `models` (version lookup), `gpu` (fit check), the UoW and `EndpointPublisher` (a port, implemented with Postgres and Redis pub/sub).
- **Isolated testing.** `next_state` gets table-driven unit tests covering every transition. Reconciler tests use `FakeClusterAdapter` and `FrozenClock` to simulate timeouts. An end-to-end test runs on kind with the mock runtime.

## 9. `gpu` — GPU resource management

- **Responsibility.** Aggregate GPU inventory per cluster from `ClusterAdapter.gpu_inventory`, and utilization through `GpuMetricsSource`. Provide the **fit check** used by the controller. It does **not** schedule.
- **Interface.**
  ```python
  class GpuMetricsSource(Protocol):                 # "prometheus" | "none"
      async def utilization(self, cluster_id: str) -> list[GpuSample]   # util %, mem used/total, temp, power
  class GpuService:
      async def resources(self, cluster_id: str | None) -> list[ClusterGpuSummary]
      def fit(self, version: ModelVersion, gpu_class: GpuClass, gpus_per_replica: int, tp: int) -> FitResult
  ```
  `fit` rules: `tp == gpus_per_replica` (pipeline parallel is out of scope for v1), `required_gpu_memory_gib <= gpu_class.memory_gib * gpus_per_replica * headroom`, and the class must exist in the target cluster profile.
- **Dependencies.** `clusters`, `config`.
- **Isolated testing.** `fit` is pure and table-tested. `PrometheusGpuMetricsSource` is tested against recorded Prometheus API responses.

## 10. `router` — Model routing

- **Responsibility.** Given a model name and a request context, choose an upstream endpoint, or explain why none is available. It keeps the in-memory endpoint table, health state (passive circuit breaker) and in-flight counters. It does **no** HTTP proxying itself.
- **Interface.**
  ```python
  class EndpointRegistry(Protocol):                 # backed by Postgres snapshot + Redis invalidation
      async def candidates(self, model: str, project_id: str) -> list[EndpointState]
  class RoutingPolicy(Protocol):
      name: str                                     # round_robin | least_connections | weighted | priority
      def select(self, candidates: Sequence[EndpointState], ctx: RouteContext) -> EndpointState | None
  class Router:
      async def route(self, model: str, ctx: RouteContext) -> RouteDecision      # endpoint or RouteError
      def report(self, endpoint_id: str, outcome: CallOutcome) -> None           # feeds circuit breaker
      def acquire(self, endpoint_id) -> Lease                                    # in-flight accounting
  ```
  **The router alone owns alias resolution on the hot path.** `EndpointRegistry` gives it a snapshot built from the `model_aliases`, `alias_targets`, `deployments` and `deployment_endpoints` tables. The `gateway` adapter loads that snapshot and refreshes it when invalidated. The router resolves `model` (alias, then slug, then public alias) inside the snapshot, so it never imports `models`. **Health-aware routing is a filter applied before every policy**, not a policy of its own. Endpoints that are not `READY`, or whose circuit is open, are removed first. `priority` groups endpoints into tiers and fails over. `weighted` supports canary splits. **`least_connections` uses the in-flight count local to each gateway replica.** This is documented as approximate. Routing and `GET /v1/models` only use **`deployment_endpoints.ready = true`**, never `deployments.state`. A deployment that moves back to `PENDING` for a new generation keeps serving from its old ready endpoints until the new revision replaces them.
- **Dependencies.** None besides `core`. The registry is injected.
- **Isolated testing.** Pure unit tests per policy, including statistical tests for weighted routing. Circuit breaker tests use `FrozenClock`.

## 11. `gateway` — Unified inference API

- **Responsibility.** Serve `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/models`, `/health` and `/ready`. It validates requests, authenticates API keys, enforces quotas, routes and proxies. It streams SSE through to the client and measures TTFT, TPOT and end-to-end latency. It emits usage events and maps errors to the OpenAI format.
- **Interface.**
  ```python
  class UpstreamClient(Protocol):                   # httpx-based
      async def send(self, endpoint: EndpointState, req: UpstreamRequest) -> UpstreamResponse
      def stream(self, endpoint, req) -> AsyncIterator[bytes]
  class UsageSink(Protocol):                        # Redis Stream → worker → Postgres
      async def emit(self, event: UsageEvent) -> None
  ```
  **Proxy rules.**
  - Rewrite `model` to the engine's served name.
  - Inject `stream_options.include_usage` when the runtime supports it.
  - Enforce `connect`, `first_byte` (TTFT), `idle` and `total` timeouts.
  - **On client disconnect, cancel the upstream request.**
  - Retry on another endpoint only if no byte has been sent to the client yet and the failure is a connect error or upstream `503`.
  - Cap the request body (configurable, and larger for vision payloads).
- **Dependencies.** `router`, `security` (`Authenticator`, `QuotaEnforcer`), `monitoring`.
- **Isolated testing.** API tests run with `TestClient` against an in-process `mock-runtime` through an `ASGITransport` upstream. Streaming tests assert chunk order, timeouts, cancellation and retry-before-first-byte.

## 12. `security` — Authentication, authorization, quotas and audit

- **Responsibility.** Principals (users and service accounts), projects, role bindings, API keys, RBAC decisions, rate limits and quotas, and the audit log.
- **Interface.**
  ```python
  class Authenticator(Protocol):     async def authenticate(self, headers) -> Principal          # api key now, OIDC later
  class Authorizer:                  def require(self, p: Principal, action: Action, resource: ResourceRef) -> None
  class QuotaEnforcer(Protocol):     async def check_and_consume(self, p: Principal, cost: RequestCost) -> QuotaDecision
  class AuditLogger(Protocol):       async def record(self, entry: AuditEntry) -> None
  ```
  Roles: `platform-admin`, `project-admin`, `developer` (manage models and deployments), `viewer`, and `inference` (service accounts: `/v1/*` only). A key is shown once. It is stored as `prefix` plus `HMAC-SHA256(pepper, key)`, and the gateway caches lookups in Redis for 60s, with explicit invalidation on revoke.
- **Dependencies.** UoW and Redis.
- **Isolated testing.** The RBAC matrix is table-tested. The token bucket is tested with a fake Redis (or Redis in testcontainers) and `FrozenClock`.

## 13. `monitoring` — Observability plumbing

- **Responsibility.** Per-app Prometheus registry and HTTP metrics (`HttpMetrics`), the shared pure-ASGI middleware (`RequestIdMiddleware`, `AccessLogMiddleware`, `MetricsMiddleware`), the shared `/health`, `/ready` and `/metrics` routes (`build_ops_router`), and later OpenTelemetry tracer setup (OTLP exporter, optional) and a query client for Prometheus (used by `gpu`).
- **Platform metrics, measured at the gateway:** `neuronix_requests_total{model,status}`, `neuronix_request_duration_seconds`, `neuronix_ttft_seconds`, `neuronix_tpot_seconds`, `neuronix_tokens_total{direction}`, `neuronix_inflight_requests`, `neuronix_upstream_errors_total{reason}`.
- **Controller metrics:** `neuronix_deployments{state}` and `neuronix_reconcile_duration_seconds`.
- Engine metrics such as KV cache and queue depth are scraped **directly** from engine pods. Grafana joins them by the labels `neuronix_deployment_id` and `neuronix_model`.
- **Dependencies.** `core` (and `starlette`/`fastapi` for the shared HTTP plumbing).
- **Isolated testing.** Metric registration is unit-tested. Dashboards are checked as JSON in CI (the dashboards themselves are linted).

## 14. `workers` — Background execution

- **Responsibility.** Host long-running loops inside the `worker` process: the leader-elected reconciler, the job consumer (`SELECT … FOR UPDATE SKIP LOCKED`), the usage stream consumer and the cluster inventory sync.
- **Interface.**
  ```python
  class JobHandler(Protocol):
      kind: str                                     # "noop" now; "hub_import" | "registry_sync" later
      async def handle(self, job: Job) -> None      # must be idempotent; raise to retry with backoff
  class JobRepository(Protocol):                    # enqueue, claim (SKIP LOCKED + lease recovery),
      ...                                           # mark_succeeded, mark_failed -> requeue or dead
  class JobUnitOfWork(Protocol):                    # jobs + commit; SqlUnitOfWork in `database`
      ...
  class LeaseLock(Protocol):                        # try_acquire / still_held / release
      ...                                           # PgAdvisoryLock (workers.adapters.pg_leader)
  class LeaderElector(Protocol):
      async def run_while_leader(self, fn: Callable[[], Awaitable[None]]) -> None
  ```
  `JobRunner` (claim → dispatch → retry/dead-letter, handler timeout = lease) and `LockLeaderElector` (acquire, heartbeat, cancel the work on loss, survive lock errors) are pure logic over these ports.
- **Dependencies.** `core`; `database` provides the SQL implementations and `bootstrap` wires them.
- **Isolated testing.** Job queue semantics (exactly one consumer, retry, dead-letter) are tested against Postgres in testcontainers. Leader election is tested with two in-process electors.

## 15. `api` — Management REST API

- **Responsibility.** HTTP transport only. It holds `/api/v1/*` routers, request and response schemas, pagination, `Idempotency-Key` handling, problem+json errors and OpenAPI generation. **There is no business logic here.**
- **Dependencies.** The module services.
- **Isolated testing.** Route tests use `TestClient` with fake services. An OpenAPI snapshot test catches unintended contract changes.

## 16. `bootstrap` — Composition root and CLI

- **Responsibility.** `neuronix` CLI (Typer): `api`, `gateway`, `worker`, `db upgrade|downgrade|current`, `clusters validate|schema`, `config show` and `version` (later `mock-runtime` and `bootstrap-admin`). It builds the dependencies per role from `Settings` (`build_api_app`, `build_gateway_app`, `run_worker_process`), opens resources in the app lifespan so a missing secret fails startup, and turns expected errors into a one-line message and a non-zero exit code.
- **Isolated testing.** Smoke tests build each container with `env=test` and assert that every port is bound.

---

## Module dependency graph (allowed imports)

```text
api ─────────┐            gateway ──► router
             ▼               │  └───► security
       models, deployment,   └──────► monitoring
       security, gpu, clusters
deployment ──► runtimes, clusters, gpu, models
clusters ───► runtimes (WorkloadSpec type only), config
models ─────► registry
workers ────► deployment, models, security (usage), clusters
all ────────► core, config        database implements *Repository ports
```

Cycles are forbidden. This is enforced by `import-linter` in CI.
