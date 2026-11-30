# Cluster Adapter & Multi-cluster Deployment Design

**Status:** Accepted (Phase 0, 2026-11-29)
**Related:** ADR-0008 (runtime adapter / WorkloadSpec), ADR-0009 (cluster adapter), ADR-0010 (config and secrets), ADR-0011 (artifact delivery)

## 1. Goal

Deploy model workloads to any number of Kubernetes or RKE2 clusters (and to a single Docker host for dev) **only by adding configuration**. No cluster IP, namespace, GPU resource name, storage class or hostname appears in the source code.

## 2. The split: what versus how versus where

```text
DeploymentReconciler          what:  desired deployment (model version, engine, gpu_class, replicas)
     │
     ├─► RuntimeAdapter       how:   engine → WorkloadSpec (image, args, probes, ports, resources in logical terms)
     │
     └─► ClusterAdapter       where: WorkloadSpec + ClusterProfile → concrete objects on a concrete cluster
```

`WorkloadSpec` uses **logical** values such as `gpu_class: a100-80g` and `image: {repository: vllm/vllm-openai, tag: X}`. The `ClusterProfile` resolves them into physical values: the resource name, node selectors, tolerations, the registry mirror and pull secrets.

## 3. `ClusterAdapter` contract

```python
class ClusterAdapter(Protocol):
    kind: ClassVar[str]                                   # "kubernetes" | "docker" | "fake"  (future: "agent")
    profile: ClusterProfile

    async def check_connectivity(self) -> ClusterHealth   # reachable, version, permissions OK (SelfSubjectAccessReview)
    async def apply(self, spec: WorkloadSpec, ref: WorkloadRef) -> ApplyResult
    async def observe(self, ref: WorkloadRef) -> WorkloadObservation
    async def endpoints(self, ref: WorkloadRef) -> list[EndpointAddress]
    async def delete(self, ref: WorkloadRef) -> DeleteResult
    async def gpu_inventory(self) -> GpuInventory
    async def list_managed(self) -> list[WorkloadRef]     # all objects labelled managed-by=neuronix
```

**Normative behaviour, which every adapter must pass in `tests/contract/test_cluster_adapter.py`:**

1. `apply` is **idempotent**. Applying the same spec twice changes nothing. A changed spec updates the workload in place, as a rolling update.
2. `delete` is idempotent. Deleting something that is not there returns `DeleteResult(already_absent=True)`.
3. `observe` never raises for "not found". It returns `WorkloadObservation(exists=False)`. It raises `ClusterUnavailable` only when the cluster itself is unreachable.
4. `observe` reports these normalised fields, whatever the backend:
   ```python
   class WorkloadObservation(BaseModel):
       exists: bool
       desired_replicas: int
       scheduled: int  # pods bound to a node
       running: int  # main container running
       ready: int  # readiness probe passing
       generation_applied: int  # spec generation currently rolled out
       conditions: list[
           Condition
       ]  # normalised reasons: Unschedulable, ImagePullError, ArtifactFetchError,
       # OOMKilled, CrashLoop, Evicted, ProbeFailing
       last_messages: list[str]  # truncated, secrets-free
   ```
5. Every object the adapter creates carries the labels `app.kubernetes.io/managed-by=neuronix`, `neuronix.io/deployment-id=<id>` and `neuronix.io/generation=<n>`. Orphan cleanup uses these labels.
6. Adapters never read the platform database. They get everything they need from `WorkloadSpec` and `ClusterProfile`.

The reconciler turns `WorkloadObservation` into state transitions with the pure function `next_state` (see `component-design.md` §8). The adapters do **not** know about platform states.

## 4. `ClusterProfile` schema

There is one YAML document per cluster. It is validated by a Pydantic model, and `configs/clusters/schema.json` is generated from that model. It contains **no secrets**, only references.

```yaml
apiVersion: neuronix.io/v1alpha1
kind: ClusterProfile
metadata:
  name: gpu-cluster-a                 # stable ID used in API (cluster field)
  labels: { environment: production, region: hn-dc1 }
spec:
  adapter: kubernetes                 # kubernetes | docker | fake
  environment: production             # used by approval policy (Phase 6)

  access:                             # how the worker reaches the cluster API
    mode: kubeconfig                  # in-cluster | kubeconfig | token
    credentialsRef: k8s-secret://neuronix-system/cluster-a-access#kubeconfig
    context: null                     # optional kubeconfig context

  namespaces:
    workloads: neuronix-models        # where model Deployments go (must exist; created by workload-cluster chart)

  images:
    registry: registry.internal.example:5000   # rewrite registry for all images (air-gapped mirror); null = as-is
    pullSecrets: [regcred]

  gpuClasses:                         # logical class → physical scheduling
    - name: a100-80g
      resourceName: nvidia.com/gpu    # MIG example: nvidia.com/mig-3g.40gb
      memoryGiB: 80
      nodeSelector: { nvidia.com/gpu.product: NVIDIA-A100-SXM4-80GB }
      tolerations:
        - { key: nvidia.com/gpu, operator: Exists, effect: NoSchedule }
      runtimeClassName: nvidia        # optional, cluster-dependent
      maxGpusPerReplica: 8

  modelStorage:                       # how weights reach pods (ADR-0011)
    artifactEndpoint: https://s3.internal.example   # S3 endpoint as seen FROM this cluster
    credentialsSecret: neuronix-artifact-reader     # Secret name inside workloads namespace
    cache:
      type: emptyDir                  # emptyDir | pvc | hostPath
      sizeLimit: 200Gi
      storageClassName: null          # for pvc
      hostPath: null                  # e.g. /var/lib/neuronix/model-cache (node-local reuse)

  exposure:                           # how the gateway reaches model endpoints (G3, G4)
    mode: service-dns                 # service-dns | ingress | gateway-api
    # for ingress / gateway-api:
    baseDomain: null                  # e.g. models-a.example.internal → <slug>.models-a.example.internal
    ingressClassName: null            # e.g. traefik (RKE2 ≥ 1.36 default), nginx, …
    gatewayRef: null                  # { name: shared-gw, namespace: gateway-system } for HTTPRoute
    tls: { secretName: null }
    upstreamAuth:
      tokenRef: null                  # shared bearer token gateway → spoke ingress

  defaults:
    podSecurityContext: { runAsNonRoot: false }   # some engine images need root; restrict per cluster
    priorityClassName: null
    extraLabels: {}
    extraAnnotations: {}

  limits:
    maxReplicasPerDeployment: 8
    maxConcurrentDeployments: 50
```

**Where profiles live.**

- The repo holds `configs/clusters/local-docker.yaml`, `local-kind.yaml` and `examples/*.example.yaml`, with placeholders only.
- Real profiles live in a **private ops repository** or in Helm values (`clusters.profiles` in values), rendered into a ConfigMap. Credentials live in Kubernetes Secrets, created manually or through External Secrets, Sealed Secrets or SOPS.
- The worker loads profiles at startup and when the ConfigMap changes (it polls its hash). It then upserts the `clusters` table. The API exposes clusters **read-only**, so the profile files stay the single source of truth, which makes them GitOps-friendly.

## 5. Adapter implementations

| Adapter | Phase | Backend | Notes |
|---|---|---|---|
| `fake` | 1 | In-memory | Scriptable outcomes (`schedule_after`, `fail_with`) for unit and reconciler tests |
| `docker` | 3 | Docker Engine API (socket or `DOCKER_HOST`) | Dev and single GPU host. Runs one container per replica on a user network. GPU through device requests. Endpoints use container DNS. **Not HA. Not for multi-tenant production.** |
| `kubernetes` | 4 | Kubernetes API over `httpx` (no client library: five operations are all it needs) | Works for vanilla K8s, RKE2, k3s and kind. Server-side apply with field manager `neuronix-controller`. Credentials: in-cluster service account or a token/client-certificate kubeconfig (exec plugins are rejected) |
| `agent` | Post-v1 | Pull-based agent in the spoke | For firewalled spokes. Same contract |

### 5.1 Objects rendered by the `kubernetes` adapter

*As implemented in Phase 4:* objects are named `nx-<deployment-id>` (a slug is unique per project, not per cluster); endpoints come from the pods' IPs (`service-dns`) or one stable URL (remote modes) instead of EndpointSlices; the adapter does not create NetworkPolicies or PodMonitors (the workload-cluster chart offers the NetworkPolicies); `modelStorage.cache.type: pvc` is rejected; `HTTPRoute` and `Ingress` hosts are `<name>.<baseDomain>`. The rendered manifests validate against the Kubernetes 1.31 schemas.

| Object | Purpose |
|---|---|
| `Deployment` | Engine pods. `strategy: RollingUpdate`. `maxSurge` is configurable, because surging GPU pods needs spare GPUs, so the default is `maxSurge: 0, maxUnavailable: 1` |
| Init container `model-fetcher` | S3 to the cache volume. It skips the download if the cache already holds a matching digest |
| `Service` (headless) | Per-pod endpoint discovery for `service-dns` exposure |
| `Service` (ClusterIP) | Stable name for `ingress` / `gateway-api` exposure |
| `Ingress` or `HTTPRoute` | Only when `exposure.mode` is not `service-dns` |
| `PodDisruptionBudget` | When `replicas > 1` |
| `NetworkPolicy` | Allows ingress only from the gateway (by namespace and pod labels) and from monitoring |
| `PodMonitor` | Optional, when the `monitoring.coreos.com` CRD exists (discovered through `check_connectivity`) |

Probes come from `WorkloadSpec.probes`:

- A `startupProbe` with a long `failureThreshold`, sized to `loading_timeout`, so liveness does not kill a model that is still loading.
- A `readinessProbe` against the engine's ready endpoint.
- A `livenessProbe` against its health endpoint.

`terminationGracePeriodSeconds` and a `preStop` sleep let in-flight requests drain after the router has withdrawn the endpoint.

### 5.2 Permissions required in a target cluster

The `neuronix-workload-cluster` chart creates a ServiceAccount with a namespaced `Role` in the workloads namespace. It covers Deployments, Services, Ingresses, HTTPRoutes, PDBs, NetworkPolicies and PodMonitors (full CRUD), plus pods, pod logs, events and EndpointSlices (read). A small `ClusterRole` grants read access to nodes for GPU inventory. **There are no cluster-admin rights.**

## 6. Endpoint exposure and the cross-cluster path

| `exposure.mode` | Gateway location | Endpoint URL form | Balancing |
|---|---|---|---|
| `service-dns` | In the same cluster | `http://<pod-ip>:<port>` from the headless EndpointSlice | The router balances per pod (least-connections works) |
| `ingress` | Anywhere | `https://<slug>.<baseDomain>` | The router balances per deployment. The spoke ingress balances pods |
| `gateway-api` | Anywhere | Same, through an `HTTPRoute` attached to `gatewayRef` | Same |
| `docker` (implicit) | Same Docker network | `http://<container-name>:<port>` | Per container |

For remote modes, the gateway authenticates to the spoke with `upstreamAuth.tokenRef`. The spoke's ingress validates it, either at the edge or through a small auth middleware. mTLS can replace the token in Phase 6. The engine pods are **never exposed without auth**.

## 7. Scope: bare metal

- **Production bare metal = RKE2 on bare-metal servers**, using the `kubernetes` adapter. This is the recommended path.
- **A single GPU host without Kubernetes** uses the `docker` adapter. It is supported for dev, demos and single-node labs, with no HA guarantees.
- Slurm, Nomad and SSH-based orchestration are **out of scope** for v1. Any of them would be a new `ClusterAdapter` with no changes above the port.

## 8. Installing the platform itself (meaning A of "deploy")

```bash
helm upgrade --install neuronix oci://<registry>/charts/neuronix \
  --namespace neuronix-system --create-namespace \
  -f values-production.yaml            # placeholders from repo
  -f ../ops-repo/clusters/hub-1/values.yaml   # real: hosts, image registry, external DB/Redis/S3 refs, cluster profiles
```

| Values section | Configures |
|---|---|
| `image.repository` / `image.tag` / `imagePullSecrets` | Registry and organisation. No hardcoded registry |
| `api`, `gateway`, `worker` | Replicas, resources, HPA, PDB, nodeSelector |
| `edge.mode` | `ingress` (with `className`, `hosts`, `tls`) or `gatewayApi` (with `parentRefs`, `hostnames`) or `none` |
| `externalDatabase.dsnSecretRef`, `externalRedis.urlSecretRef`, `objectStorage.*` | External stateful dependencies, as secret refs |
| `postgresql.enabled`, `redis.enabled`, `minio.enabled` | **Not implemented**: this release bundles no sub-charts; PostgreSQL, Redis and S3 are always external (`secrets.*`, `storage.*`) |
| `clusters.profiles` | Inline cluster profiles rendered into a ConfigMap. Real values come from the ops repo |
| `clusters.inCluster.enabled` | Register the hosting cluster itself (T1) using the worker's own ServiceAccount |
| `monitoring.serviceMonitor.enabled`, `monitoring.dashboards.enabled` | Prometheus Operator integration, if present |
| `networkPolicy.enabled` | Default-deny for the platform namespace |
| `migrations.hook` | Run `neuronix db upgrade` as a pre-install and pre-upgrade hook |

## 9. Runbook: onboarding a new GPU cluster (zero code change)

1. **Prerequisites on the target.** Kubernetes or RKE2, NVIDIA GPU Operator (driver, device plugin, GFD, DCGM exporter), a default StorageClass if a `pvc` cache is used, and an ingress or Gateway API controller if `exposure` is not `service-dns`.
2. `helm install neuronix-workload-cluster deploy/helm/neuronix-workload-cluster -n neuronix-models --create-namespace -f <ops>/clusters/<name>/workload-values.yaml`
3. Create the credentials for the controller ServiceAccount (a token-based kubeconfig). Store them as a Secret in the hub and mount it into the worker (`clusters.credentials` in the chart); the profile refers to the mounted file with `credentialsRef: file:///etc/neuronix/clusters/<name>/kubeconfig`. See [install.md](install.md).
4. Create the artifact-reader Secret in the target's workloads namespace.
5. Write `<ops>/clusters/<name>/profile.yaml` from `configs/clusters/examples/rke2-a100.example.yaml`.
6. `neuronix clusters validate <profile.yaml>` checks the schema. With `--connect`, it also checks reachability, RBAC (`SelfSubjectAccessReview`), that the namespace exists, that the GPU resource is visible on nodes and that the CRDs it needs are present.
7. Add the profile to the hub values and run `helm upgrade` (or merge the PR in GitOps).
8. Verify that `GET /api/v1/clusters/<name>` reports `status: ready` with GPU inventory.
9. Deploy the `mock` engine, then a small real model, as a smoke test (`examples/model-deployment/`).
