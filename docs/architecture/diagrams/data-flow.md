# Data Flows

## 1. Inference request path (hot path)

```mermaid
flowchart LR
    c["Client"] -->|"HTTPS"| e["Edge (TLS)"]
    e --> a["gateway: authenticate<br/>(Redis key cache → Postgres)"]
    a --> q["quota check<br/>(Redis token bucket)"]
    q --> r["router: resolve alias in snapshot<br/>→ ready endpoints → health filter → policy"]
    r --> p["proxy (httpx)<br/>timeouts · cancel on disconnect"]
    p -->|"HTTP / SSE"| m["Model endpoint<br/>(engine pod)"]
    m -->|"tokens / chunks"| p
    p -->|"SSE passthrough"| c
    p -.->|"UsageEvent"| rs[("Redis Stream")]
    rs -.-> w["worker: usage consumer"] -.->|"batch insert"| pg[("Postgres usage_records")]
    p -.->|"metrics: TTFT, TPOT, e2e"| prom["Prometheus"]
```

## 2. Endpoint discovery (control → data plane)

```mermaid
flowchart LR
    k8s["Cluster: EndpointSlices / Ingress status"] -->|"ClusterAdapter.endpoints"| ctl["worker: reconciler"]
    ctl -->|"check_serving OK"| pg[("Postgres<br/>deployment_endpoints")]
    ctl -->|"PUBLISH endpoints.changed"| redis[("Redis pub/sub")]
    redis -->|"invalidate"| gw1["gateway replica 1<br/>in-memory snapshot"]
    redis -->|"invalidate"| gw2["gateway replica N"]
    gw1 -->|"reload (also periodic every 10s)"| pg
    gw2 -->|"reload"| pg
```

If Redis pub/sub messages are lost, the gateways still converge through the periodic reload. Redis is an optimisation, not a source of truth.

## 3. Model artifact flow

```mermaid
flowchart LR
    subgraph ingest["Ingest"]
        up["Client / CLI upload"] -->|"presigned multipart PUT"| s3[("S3 / MinIO<br/>models/project/name/version/")]
        hf["HF-compatible hub"] -->|"worker job: hub_import"| s3
    end
    api["api: finalize_upload<br/>verify size + sha256"] -->|"status=ready"| pg[("Postgres model_versions")]
    s3 -. stat .-> api
    pg -.->|"registry_sync job"| ml["MLflow (optional)<br/>registered model + version → s3 URI"]

    subgraph serve["Serve"]
        init["init container: model-fetcher"] -->|"GET objects"| s3
        init -->|"write"| vol[("volume: emptyDir / PVC / node cache")]
        vol -->|"read-only mount"| eng["engine container"]
    end
    pg -->|"artifact_uri in WorkloadSpec"| init
```

## 4. Telemetry flow

```mermaid
flowchart LR
    subgraph sources["Sources"]
        g["gateway /metrics"]
        a["api /metrics"]
        w["worker /metrics"]
        e["engine /metrics<br/>(vLLM etc.)"]
        d["DCGM exporter"]
        n["node-exporter / kube-state-metrics"]
    end
    sources -->|"scrape (ServiceMonitor or static)"| prom["Prometheus"]
    logs["stdout JSON logs (all pods)"] --> alloy["Grafana Alloy"] --> loki["Loki"]
    traces["OTel SDK spans"] -->|"OTLP"| col["OTel Collector"] --> tempo["Tempo / Jaeger (optional)"]
    prom --> graf["Grafana"]
    loki --> graf
    tempo --> graf
    prom -->|"PromQL (GpuMetricsSource)"| api2["api: GET /api/v1/gpu/resources"]
```
