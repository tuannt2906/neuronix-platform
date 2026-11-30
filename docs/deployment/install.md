# Installing Neuronix and onboarding a cluster

**Status:** charts and the Kubernetes adapter are implemented in Phase 4 and **verified offline only** (lint, render, schema validation, a fake API server). Nothing here has run on a real cluster yet; [server-verification.md](../operations/server-verification.md) lists what to check, in order.

There are two separate things to install, and they may live in different clusters:

| Chart | Where | What it does |
|---|---|---|
| `deploy/helm/neuronix` | the **hub**: the cluster that hosts the platform | api, gateway, worker (controller), migration hook, edge, optional HPA, PDB, NetworkPolicy, monitors |
| `deploy/helm/neuronix-workload-cluster` | each **target** cluster that runs models | the workloads namespace and a least-privilege Role for the controller (no cluster-admin) |

The hub and a target can be the same cluster. PostgreSQL, Redis and S3-compatible storage are **external**: this release does not bundle them.

## 1. Prerequisites

- Kubernetes 1.27 or later (kind, RKE2, k3s or a managed distribution).
- External PostgreSQL 15+, Redis 7+ and an S3-compatible bucket reachable from the hub's pods.
- For GPUs on a target: the NVIDIA GPU Operator (driver, device plugin, GPU Feature Discovery). Check the node labels and the resource name before writing the profile.
- An image of the platform in a registry the clusters can pull from (`docker build -f deploy/docker/Dockerfile .`).

## 2. Install the hub

1. Create the secret the pods read. It must exist **before** the install, because the migration hook uses it:

   ```bash
   kubectl create namespace neuronix-system
   kubectl -n neuronix-system create secret generic neuronix-secrets \
     --from-literal=database-url='postgresql+asyncpg://USER:PASS@HOST:5432/neuronix' \
     --from-literal=redis-url='redis://HOST:6379/0' \
     --from-literal=api-key-pepper="$(openssl rand -hex 32)" \
     --from-literal=s3-access-key=... --from-literal=s3-secret-key=...
   ```

   In production create it with External Secrets, Sealed Secrets or SOPS instead. The pepper must be identical for every replica, and changing it invalidates every API key.

2. Copy `values-production.yaml` (or `values-staging.yaml`) into your **private** ops repository, replace every `REPLACE-ME`, and add your engine images and cluster profiles (see 4 below).
3. `helm upgrade --install neuronix deploy/helm/neuronix -n neuronix-system -f ops/values.yaml`
4. Create the first administrator (the key is printed once): `kubectl -n neuronix-system exec deploy/neuronix-api -- neuronix bootstrap-admin`.

The chart's `values.schema.json` rejects a misspelled `edge.mode`, a missing secret name and similar mistakes at render time.

## 3. Prepare a target cluster

In the cluster that will run models:

```bash
helm upgrade --install neuronix-workload-cluster deploy/helm/neuronix-workload-cluster \
  -n neuronix-models --create-namespace
```

Then:

- **Remote hub:** the chart creates a ServiceAccount `neuronix-controller` and a token Secret. Build a kubeconfig from them (server URL, cluster CA and that token), and store it as a Secret **in the hub's namespace**:

  ```bash
  kubectl -n neuronix-system create secret generic cluster-a-access --from-file=kubeconfig=./cluster-a.kubeconfig
  ```

- **Same cluster as the hub:** skip the token and bind the Role to the hub's worker instead, with `--set controller.serviceAccount.create=false --set controller.subjects[0].kind=ServiceAccount --set controller.subjects[0].name=neuronix --set controller.subjects[0].namespace=neuronix-system`. The hub's ServiceAccount is named after its Helm release (`neuronix` for `helm install neuronix ...`; check with `kubectl -n neuronix-system get sa`, or set `serviceAccount.name`), and the worker mounts its token only when a profile uses `access.mode: in-cluster`. The profile then uses `access.mode: in-cluster`.
- Create the artifact-reader Secret in the workloads namespace, with keys `S3_ACCESS_KEY` and `S3_SECRET_KEY` (the model-fetcher init container reads it): `kubectl -n neuronix-models create secret generic neuronix-artifact-reader --from-literal=S3_ACCESS_KEY=... --from-literal=S3_SECRET_KEY=...`

## 4. Register the cluster (configuration only)

Start from `configs/clusters/examples/rke2-a100.example.yaml`, validate it offline, then add it to the hub's values:

```yaml
clusters:
  profiles:
    - <the ClusterProfile document>
  credentials:
    - { profile: gpu-cluster-a, secretName: cluster-a-access, key: kubeconfig }
runtimes:
  vllm:    { repository: vllm/vllm-openai, tag: <the tag you verified> }
  fetcher: { repository: registry.example.internal/neuronix, tag: <same as image.tag> }
```

`clusters.credentials` mounts the Secret into the worker as a file; the profile refers to it as `credentialsRef: file:///etc/neuronix/clusters/gpu-cluster-a/kubeconfig`. (`k8s-secret://` references are not resolvable yet; use mounted files.)

```bash
neuronix clusters validate profile.yaml              # schema only, no cluster access
neuronix clusters validate --connect profile.yaml   # reachability, permissions, GPU resource on nodes
helm upgrade neuronix deploy/helm/neuronix -n neuronix-system -f ops/values.yaml
```

`--connect` resolves `credentialsRef` on the machine you run it on, so run it where that file exists (for example `kubectl exec` into the worker pod, which has the mounted kubeconfig). After the upgrade, `GET /api/v1/clusters/gpu-cluster-a` should report `status: ready` and the GPU inventory.

## 5. Smoke test

Deploy the `mock` engine first (`engine: mock`, a CPU class), then a small real model. `scripts/smoke_serving.py` runs the whole path against any stack; point it at the hub's api and gateway with `--cluster <profile name>`. Clusters whose `environment` is `production` only run **approved** versions (`approvals.required_environments`); the script approves its own version for the cluster's environment, so use an admin key, and approve real models yourself (`POST /api/v1/models/{id}/versions/{version}/approvals`).

## What the Kubernetes adapter creates

For each deployment, in the workloads namespace, named `nx-<deployment-id>` (slugs are unique per project, not per cluster): a `Deployment` (rolling update with `maxSurge: 0, maxUnavailable: 1` because surging GPU pods needs spare GPUs; a `model-fetcher` init container when the engine has weights; `startup`, `readiness` and `liveness` probes; a `preStop` sleep so the router can withdraw the endpoint first), a `Service` (headless for `service-dns`), a `PodDisruptionBudget` when there is more than one replica, and an `Ingress` or `HTTPRoute` for the remote exposure modes. Every object carries `app.kubernetes.io/managed-by=neuronix` and `neuronix.io/deployment-id`. Objects are applied with server-side apply (field manager `neuronix-controller`).

Updates: on Kubernetes, a change that leaves the pod template alone (a replica count) restarts nothing, and a template change rolls the pods one at a time; the deployment becomes `READY` for the new generation only once every pod runs the new template (until then the old pods keep serving). On the `docker` adapter (development only) any generation change recreates every container, which is a short outage.

Known limits of this release: `modelStorage.cache.type: pvc` is rejected (use `emptyDir` or `hostPath`); endpoints are read from the deployment's pods (not EndpointSlices); the remote-exposure upstream token is not enforced yet (Phase 6); NetworkPolicies are optional and come from the chart values.
