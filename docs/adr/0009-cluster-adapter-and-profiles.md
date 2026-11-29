# ADR-0009: Cluster adapter, cluster profiles, multi-cluster and bare-metal scope

**Status:** Accepted · **Date:** 2026-11-29

## Context
The platform must deploy to independent Kubernetes and RKE2 GPU clusters "only by configuration" (spec §1, §6). It must start with one cluster and avoid building a distributed control plane prematurely. "Bare Metal" is listed as a deployment target.

## Decision
- A **`ClusterAdapter` port** with a normative contract (apply, observe, endpoints, delete, gpu_inventory, check_connectivity, list_managed) and a shared contract test suite. See `docs/deployment/cluster-adapter.md`.
- Implementations: `fake` (tests), `docker` (dev and single host), `kubernetes` (K8s, RKE2, k3s, kind). `agent` (pull-based) is future work.
- A **`ClusterProfile`** YAML schema per cluster holds every cluster-specific value: access reference, namespaces, image registry mirror, GPU classes (resource name, selectors, tolerations, memory), model storage and cache, endpoint exposure and limits. Profiles are **declarative**. The worker syncs them into the `clusters` table, and the API is read-only for clusters.
- **Push model first.** The hub's worker calls each spoke's Kubernetes API with a **namespaced, least-privilege ServiceAccount** created by the `neuronix-workload-cluster` chart.
- **v1 ships T1 (one cluster)**, with the in-cluster profile. T2 (hub and spoke) is enabled in Phase 6 by adding profiles and `exposure: ingress/gateway-api`. The code paths are the same.
- **Bare metal.** Production bare metal means RKE2 on bare-metal nodes, using the `kubernetes` adapter. A single non-K8s GPU host uses the `docker` adapter, for dev and labs only. Slurm, Nomad and SSH are out of scope.
- **Scheduling** is left to kube-scheduler. The platform only does a **fit check** (GPU class exists, memory is sufficient, TP equals GPUs per replica) and enforces timeouts.

## Consequences
- A new cluster is one profile plus one Secret plus one chart install, with no code (runbook in the cluster adapter doc §9).
- The push model needs network reachability from the hub to each spoke's API server. Firewalled spokes need the future `agent` adapter.
- Cross-cluster inference needs spoke ingress with TLS and an upstream token, which is documented in the profile's `exposure` section.

## Alternatives considered
- **Karmada, Open Cluster Management, or Rancher Fleet for workload placement.** Powerful, but they add a federation control plane before it is needed, and they do not know about model readiness. They may later back an adapter. Rejected for v1.
- **Storing kubeconfigs in the DB.** A high-value secret at rest in the application DB. Rejected in favour of `credentialsRef`.
