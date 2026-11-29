# Multi-cluster Topology

## T1 — Single cluster (v1 target)

```mermaid
flowchart TB
    subgraph c1["Cluster (RKE2)"]
        subgraph sys["ns: neuronix-system"]
            api["api"]
            gw["gateway"]
            wk["worker"]
        end
        subgraph mdl["ns: neuronix-models"]
            d1["deployment qwen3-8b<br/>pods x2 (headless svc)"]
            d2["deployment bge-m3<br/>pod x1"]
        end
        gpuop["GPU Operator + DCGM"]
    end
    edge["Edge (Gateway API / Ingress)"] --> gw
    edge --> api
    wk -->|"in-cluster ServiceAccount"| mdl
    gw -->|"service-dns: per-pod endpoints"| d1
    gw --> d2
```

## T2 — Hub and spoke (Phase 6)

```mermaid
flowchart TB
    subgraph hub["Hub cluster (CPU only)"]
        api["api"]
        gw["gateway"]
        wk["worker"]
        pg[("PostgreSQL")]
        reg["clusters table<br/>(synced from cluster profiles)"]
    end

    subgraph a["Spoke A (A100)"]
        ia["Ingress / HTTPRoute<br/>models-a.example.internal"]
        ma["model pods"]
        ia --> ma
    end
    subgraph b["Spoke B (L40S)"]
        ib["Ingress / HTTPRoute<br/>models-b.example.internal"]
        mb["model pods"]
        ib --> mb
    end

    wk -->|"K8s API via scoped SA<br/>(credentials_ref)"| a
    wk -->|"K8s API via scoped SA"| b
    gw -->|"HTTPS + upstream token<br/>exposure: ingress"| ia
    gw -->|"HTTPS + upstream token"| ib
    wk --- reg
    reg --- pg
```

Hostnames are illustrative. Every value comes from the spoke's cluster profile.

## T3 — Agent mode (future, not in v1)

```mermaid
flowchart LR
    hub["Hub api<br/>desired-state endpoint"] <-->|"spoke-initiated HTTPS (pull)"| agent["neuronix agent<br/>in spoke cluster"]
    agent -->|"local K8s API"| pods["model pods"]
    hubgw["Hub gateway"] -->|"via spoke gateway or tunnel"| pods
```

Agent mode is for spokes that do not expose their Kubernetes API to the hub. It would be implemented as `AgentClusterAdapter`, which keeps the same `ClusterAdapter` contract, so nothing above the adapter changes.
