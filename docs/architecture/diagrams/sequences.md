# Sequence Diagrams

## 1. Register a model and upload its artifacts

```mermaid
sequenceDiagram
    autonumber
    actor U as User / CLI
    participant API as api
    participant DB as PostgreSQL
    participant S3 as S3 / MinIO
    participant Q as Job queue (Postgres)
    participant W as worker
    participant ML as MLflow (optional)

    U->>API: POST /api/v1/models {name, task, architecture}
    API->>DB: insert models
    API-->>U: 201 Model
    U->>API: POST /api/v1/models/{id}/versions {version, format, quantization, ...}
    API->>DB: insert model_versions (status=registering)
    U->>API: POST .../versions/{v}/uploads {files: [name, size, sha256]}
    API->>S3: create multipart uploads
    API-->>U: 201 presigned part URLs
    loop each part (parallel)
        U->>S3: PUT part (direct, bypasses API)
    end
    U->>API: POST .../uploads/{upload_id}/complete {etags}
    API->>S3: complete multipart + stat
    API->>API: verify sizes and checksums
    API->>DB: model_versions.status=ready, artifact_uri, digest
    API->>Q: enqueue registry_sync
    API-->>U: 200 ModelVersion (ready)
    W->>Q: claim job (SKIP LOCKED)
    W->>ML: create registered model version (source = s3 URI)
    W->>DB: store registry_ref, job done
```

## 2. Deploy a model (single cluster, Kubernetes adapter)

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant API as api
    participant DB as PostgreSQL
    participant C as worker - reconciler (leader)
    participant RA as RuntimeAdapter (vllm)
    participant CA as ClusterAdapter (kubernetes)
    participant K as Kubernetes API
    participant P as Model pod
    participant R as Redis pub/sub

    U->>API: POST /api/v1/deployments (Idempotency-Key) {model_version, engine, cluster, gpu_class, replicas, params}
    API->>API: RBAC + validate params schema
    API->>DB: insert deployments (state=PENDING, generation=1)
    API->>DB: NOTIFY deployment_changed
    API-->>U: 202 Deployment (PENDING)

    DB-->>C: LISTEN deployment_changed (or periodic resync)
    C->>RA: validate + build_workload
    C->>C: gpu.fit(version, gpu_class, gpus, tp)
    C->>CA: apply(WorkloadSpec)
    CA->>K: server-side apply Deployment, Service, (Route), PDB
    C->>DB: state=SCHEDULING, event
    loop until terminal or ready (watch + resync)
        C->>CA: observe(ref)
        CA->>K: get pods, events
        K-->>CA: phases, container states, reasons
    end
    Note over P: init container fetches weights from S3, engine starts loading
    C->>DB: state=LOADING
    P-->>K: readiness probe passes
    C->>CA: endpoints(ref)
    C->>RA: check_serving(endpoint, served_name)
    RA->>P: GET /v1/models (+ optional 1-token generation)
    P-->>RA: model listed
    C->>DB: state=READY, upsert deployment_endpoints
    C->>R: PUBLISH endpoints.changed
    U->>API: GET /api/v1/deployments/{id}
    API-->>U: READY + endpoint (model name on /v1)
```

## 3. Streaming chat completion

```mermaid
sequenceDiagram
    autonumber
    actor A as Client app
    participant E as Edge (TLS)
    participant G as gateway
    participant RC as Redis
    participant RT as router (in-process)
    participant M as Model endpoint
    participant US as Usage stream

    A->>E: POST /v1/chat/completions stream=true, Bearer key
    E->>G: forward
    G->>RC: lookup key hash (cache)
    RC-->>G: principal, project, limits
    G->>RC: token bucket check (RPM, TPM estimate, concurrency)
    alt quota exceeded
        G-->>A: 429 rate_limit_exceeded + Retry-After
    end
    G->>RT: route(model, ctx)
    RT->>RT: resolve alias, filter healthy READY endpoints, apply policy
    alt no endpoint
        RT-->>G: model_not_found (404) or model_not_ready (503)
        G-->>A: OpenAI-format error
    end
    RT-->>G: endpoint + lease
    G->>M: POST /v1/chat/completions (model rewritten, include_usage)
    alt connect error or 503 before first byte
        G->>RT: report failure, route again (bounded retries)
    end
    M-->>G: first chunk
    Note over G: record TTFT
    loop chunks
        M-->>G: data chunk
        G-->>A: data chunk (passthrough)
    end
    M-->>G: final chunk with usage, then DONE
    G-->>A: DONE
    G->>RT: release lease, report success
    G->>US: emit UsageEvent (tokens in/out, latency, key, deployment)
    opt client disconnects mid-stream
        A--xG: connection closed
        G->>M: cancel upstream request (close connection)
        G->>US: emit UsageEvent (status=cancelled, partial tokens)
    end
```

## 4. Delete a deployment

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant API as api
    participant DB as PostgreSQL
    participant C as worker - reconciler
    participant R as Redis pub/sub
    participant G as gateway replicas
    participant CA as ClusterAdapter

    U->>API: DELETE /api/v1/deployments/{id}
    API->>DB: state=TERMINATING
    API-->>U: 202
    C->>DB: remove deployment_endpoints
    C->>R: PUBLISH endpoints.changed
    R-->>G: invalidate, stop routing new requests
    C->>C: wait drain_seconds (in-flight requests finish)
    C->>CA: delete(ref)
    CA-->>C: deleted
    C->>DB: state=TERMINATED, event
```

## 5. Onboard a new GPU cluster (configuration only)

```mermaid
sequenceDiagram
    autonumber
    actor O as Operator
    participant T as Target cluster
    participant S as Secret store (K8s Secret / ESO)
    participant Cfg as Cluster profile (private ops repo)
    participant W as worker
    participant API as api

    O->>T: helm install neuronix-workload-cluster (namespace, SA, RBAC, NetworkPolicy, storage)
    O->>T: create scoped token or kubeconfig for SA
    O->>S: store credentials (k8s-secret://neuronix-system/cluster-b-kubeconfig)
    O->>Cfg: add clusters/cluster-b.yaml (credentials_ref, gpu_classes, exposure, ...)
    O->>O: neuronix clusters validate cluster-b.yaml
    O->>API: rollout config (helm upgrade with updated values / ConfigMap)
    W->>W: load profiles, upsert clusters table
    W->>T: check_connectivity + gpu_inventory
    W->>API: cluster status = ready
    O->>API: GET /api/v1/clusters/cluster-b
    API-->>O: ready, GPU inventory
```
