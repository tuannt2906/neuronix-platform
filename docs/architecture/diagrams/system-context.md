# System Context & Containers

## 1. System context

```mermaid
flowchart LR
    subgraph clients["Clients"]
        app["Applications / AI agents<br/>(OpenAI SDK)"]
        ops["Platform operators<br/>(CLI / REST)"]
        ci["GitHub Actions"]
    end

    subgraph neuronix["Neuronix Platform"]
        mp["Management plane<br/>api · gateway · worker"]
    end

    subgraph infra["External dependencies"]
        pg[("PostgreSQL")]
        redis[("Redis")]
        s3[("S3 / MinIO<br/>model artifacts")]
        mlflow["MLflow<br/>(optional)"]
        hf["Hugging Face-compatible hub"]
        prom["Prometheus / Loki / Grafana"]
    end

    subgraph clusters["GPU execution clusters"]
        k8sA["Cluster A<br/>(RKE2 + GPU Operator)"]
        k8sB["Cluster B<br/>(any conformant K8s)"]
    end

    app -- "HTTPS /v1/*" --> mp
    ops -- "HTTPS /api/v1/*" --> mp
    ci -- "helm upgrade / image push" --> mp
    mp --> pg
    mp --> redis
    mp --> s3
    mp -.-> mlflow
    mp -.->|"import job"| hf
    mp -- "K8s API (ClusterAdapter)" --> k8sA
    mp -- "K8s API (ClusterAdapter)" --> k8sB
    k8sA -- "pull weights" --> s3
    k8sB -- "pull weights" --> s3
    prom -. scrape .-> mp
    prom -. scrape .-> k8sA
    prom -. scrape .-> k8sB
```

## 2. Containers (process roles)

```mermaid
flowchart TB
    edge["Edge: Gateway API / Ingress controller<br/>TLS termination + L7 routing only"]

    subgraph mgmt["Management plane (namespace: neuronix-system, configurable)"]
        api["api<br/>FastAPI /api/v1/*<br/>models · deployments · clusters · keys · audit"]
        gw["gateway<br/>FastAPI /v1/*<br/>auth · quota · router · streaming proxy"]
        worker["worker<br/>reconciler (leader) · job runner · usage consumer"]
        mig["migration Job<br/>neuronix db upgrade"]
    end

    pg[("PostgreSQL<br/>source of truth")]
    redis[("Redis<br/>rate limits · key cache · pub/sub")]
    s3[("S3 / MinIO")]
    mlflow["MLflow (optional mirror)"]

    subgraph exec["Execution plane (namespace: neuronix-models, configurable)"]
        m1["Model Deployment<br/>vLLM pod(s)"]
        m2["Model Deployment<br/>SGLang / Triton / mock pod(s)"]
    end

    edge -->|"/api/v1/*"| api
    edge -->|"/v1/*"| gw
    api --> pg
    api --> redis
    api -->|"presign"| s3
    gw --> redis
    gw -->|"endpoint snapshot"| pg
    gw -->|"proxy HTTP/SSE"| m1
    gw -->|"proxy HTTP/SSE"| m2
    worker --> pg
    worker --> redis
    worker -.-> mlflow
    worker -->|"ClusterAdapter.apply / observe"| exec
    mig --> pg
    m1 -->|"init: fetch weights"| s3
    m2 -->|"init: fetch weights"| s3
```

## 3. Internal module map (inside the single `neuronix` package)

```mermaid
flowchart LR
    subgraph entry["Entrypoints"]
        API["api"]
        GW["gateway"]
        WK["workers"]
    end
    subgraph svc["Application modules"]
        MOD["models"]
        DEP["deployment"]
        SEC["security"]
        GPU["gpu"]
        RT["router"]
    end
    subgraph ports["Adapter modules"]
        REG["registry<br/>ArtifactStore · RegistryBackend"]
        RUN["runtimes<br/>RuntimeAdapter"]
        CL["clusters<br/>ClusterAdapter"]
        DB["database<br/>UoW · repositories"]
        MON["monitoring"]
    end
    CORE["core · config"]

    API --> MOD & DEP & SEC & GPU & CL
    GW --> RT & SEC & MON
    WK --> DEP & MOD & SEC & CL
    MOD --> REG
    DEP --> RUN & CL & GPU & MOD
    GPU --> CL
    CL --> RUN
    MOD & DEP & SEC --> DB
    svc --> CORE
    ports --> CORE
```
