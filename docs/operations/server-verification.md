# Server verification checklist

Facts and behaviours that cannot be verified on a developer machine (no GPU, no Kubernetes cluster, no external services). The code treats each as configuration or an adapter constant under a test; verify the item on the target server and tick it off. **Items marked GPU or cluster are required before claiming the matching Definition-of-Done item.**

## Phase 2: model management

| # | Item | How to verify | Status |
|---|---|---|---|
| 2.1 | Presigned multipart upload against **your** S3 server (CORS, part size minimum, host binding) | Upload a 200 MB file from a client outside the network through the API; check the object size. Set `storage.public_endpoint_url` to the client-facing address | RustFS verified locally |
| 2.2 | Hugging Face listing and download (`/api/models/{repo}/tree/{rev}?recursive=true`, `lfs.oid`, `lfs.size`, `/{repo}/resolve/{rev}/{path}`) | Import a small public repo and a gated repo (set `hub.token_ref`); compare sizes and checksums | Listing documented; LFS fields and resolve URL **unverified** |
| 2.3 | MLflow Model Registry REST (`registered-models/create`, `model-versions/create`) | Set `registry.backend: mlflow`, upload a model, check MLflow lists `<project>.<model>` with the S3 source | Request fields documented; **unverified** against a live server |
| 2.4 | `NEURONIX_API_KEY_PEPPER` is a strong random secret and identical on api and worker replicas | `neuronix bootstrap-admin` on one pod, authenticate through another | pending |

## Phase 3: inference serving

| # | Item | How to verify | Status |
|---|---|---|---|
| 3.1 | vLLM flags and behaviour for the **image tag you pin** (`vllm serve`, `--served-model-name`, `--tensor-parallel-size`, `--gpu-memory-utilization`, `--max-model-len`, `--port`) | Set `runtimes.vllm.repository`/`tag`; deploy a small model on a GPU host; read the container's startup log and `GET /v1/models` | `serve` and the sizing flags confirmed from the docs; `--served-model-name` and `/health` **unverified** |
| 3.2 | vLLM metric names (`vllm:num_requests_running`, `vllm:num_requests_waiting`, `vllm:gpu_cache_usage_perc` or the newer `kv_cache_usage_perc`) | `curl <replica>:8000/metrics` | **unverified**; the adapter keeps an ordered list of names per canonical metric |
| 3.3 | Embedding engines: the vLLM adapter passes `--task embed` for embedding models, a flag whose name differs across releases | Deploy an embedding model, call `/v1/embeddings` through the gateway | **unverified** |
| 3.4 | `docker` adapter with a GPU (`DeviceRequests`, `--shm-size`) and the **model fetcher** against your S3 | Deploy a real model on a GPU host with `runtimes.fetcher` set; check the `nx-model-<version>` volume and the engine container | adapter verified with the mock engine on real Docker; GPU and fetcher against RustFS **not** verified end to end |
| 3.5 | The worker can reach the Docker socket (`DOCKER_GID`) | `make up`, then `make smoke-serving` | verified on Docker Desktop (WSL2); other hosts may need `DOCKER_GID` |
| 3.6 | Streaming through your **edge** (ingress or load balancer): no buffering, idle timeouts above `gateway.idle_timeout_seconds` | `curl -N` a streaming chat through the real edge | pending (the gateway sends `X-Accel-Buffering: no`) |
| 3.7 | Time to load a real model fits `timeouts.loading_seconds` (default 1800) | Watch a large model's deployment events | pending |
| 3.8 | The whole path with `engine=vllm` on a GPU host | Create a deployment with `engine: vllm`, a GPU class from your profile and a small model; chat and stream through the gateway (`scripts/smoke_serving.py` is the `mock` equivalent) | pending |

## Phase 4: Kubernetes

Everything below was verified **offline only** (a fake API server, schema validation of the rendered manifests, `helm lint` and `helm template`). Work through it in order on the first real cluster; start with the `mock` engine, then a small real model.

| # | Item | How to verify | Status |
|---|---|---|---|
| 4.1 | The adapter's server-side apply is accepted by a real API server (field manager `neuronix-controller`, `force=true`, content type `application/apply-patch+yaml`) | `neuronix clusters validate --connect`, then deploy `engine: mock`; `kubectl get deploy,svc -n <workloads> -l app.kubernetes.io/managed-by=neuronix` | pending |
| 4.2 | Credentials: a token kubeconfig works; a client-certificate kubeconfig works; the in-cluster mode works from the worker pod | One cluster per mode if you use them | pending (parsing unit-tested only) |
| 4.3 | RBAC is sufficient and minimal: the Role in `neuronix-workload-cluster` allows every call the adapter makes, and `SelfSubjectAccessReview` is allowed | Deploy, scale, update and delete; watch for `403` in the controller log | pending |
| 4.4 | GPU inventory: the node label in `nodeSelector` and the resource name (`nvidia.com/gpu` or a MIG name) match your nodes | `GET /api/v1/clusters/<id>` shows the expected totals | pending |
| 4.5 | The model-fetcher init container pulls weights from your S3 with the `neuronix-artifact-reader` Secret (keys `S3_ACCESS_KEY`, `S3_SECRET_KEY`) | Deploy a real model; `kubectl logs <pod> -c model-fetcher` | pending |
| 4.6 | Pod Security: the workloads namespace allows your engine image (many need root or extra capabilities); `shm` is large enough | `kubectl describe pod`; relax `namespace.podSecurity` only per cluster | pending |
| 4.7 | `preStop: sleep 5` works (the engine image has `sleep`) and `terminationGracePeriodSeconds` covers a drain | Delete a deployment while streaming; no cut streams | pending |
| 4.8 | `hostPath` cache reuse across pods on one node; `pvc` is **not supported** (rejected) | Redeploy the same model on the same node; the second start skips the download | pending |
| 4.9 | Remote exposure (`ingress`, `gateway-api`): host names resolve, TLS works, streaming is not buffered or cut (timeouts above `gateway.idle_timeout_seconds`) | Call a deployment through the edge with `curl -N` | pending; the upstream auth token is not enforced yet (Phase 6) |
| 4.10 | Chart: the migration hook runs before the pods start; the secret exists beforehand; `networkPolicy.enabled` works with your CNI; HPA needs metrics-server; `ServiceMonitor`/`PodMonitor` need the Operator CRDs; Gateway API CRDs for `edge.mode: gatewayApi` | `helm install`, then check each feature you enable | pending |
| 4.12 | Rolling updates: a replica-only change restarts no pod; a template change rolls pods one at a time and the deployment stays serving from the old pods until the new ones are ready; a crashing new pod ends in `FAILED` while the old pods keep serving (they stay routed) | Update a running deployment (replicas, then `engine_params`) and watch `kubectl get pods -w` and the deployment events | pending; the `docker` adapter recreates every container on any generation change (dev only) |
| 4.11 | kind end to end (`kind-fake-gpu.sh`, `e2e.yml`) and the image/chart build workflow | Not built in this phase | **not done** |

## Phase 5: observability and security

| # | Item | How to verify | Status |
|---|---|---|---|
| 5.1 | The three Grafana dashboards load and show data (they were validated structurally and against the code's metric names, but never opened in a running Grafana) | `make up PROFILES=observability`, run `scripts/loadtest.py`, open the dashboards | pending |
| 5.2 | DCGM exporter metric names and labels (`DCGM_FI_DEV_GPU_UTIL`, `DCGM_FI_DEV_FB_USED` in MiB, `DCGM_FI_DEV_GPU_TEMP`, `DCGM_FI_DEV_POWER_USAGE`; labels `Hostname`, `gpu`) | Query them in Prometheus on a GPU cluster | **unverified** |
| 5.3 | Engine metric names in the GPU dashboard (`vllm:num_requests_running`, `vllm:num_requests_waiting`, `vllm:gpu_cache_usage_perc` or the newer `vllm:kv_cache_usage_perc`) and the `pod` label | `curl <replica>:8000/metrics`; check the scrape config adds `pod` | **unverified** |
| 5.4 | The chart's `ServiceMonitor` and `PodMonitor` are picked up by your Prometheus Operator (label selectors) | `monitoring.serviceMonitor.labels`; check the targets page | pending |
| 5.5 | Alert thresholds fit your traffic (they are starting points) | Run the load test, then a failure drill, and see which alerts fire | pending |
| 5.6 | Redis quotas on your Redis: `EVAL` is allowed (managed offerings sometimes restrict scripts), and the concurrency lease key `nx:conc:<key>` is a single key, so Redis Cluster is fine | `neuronix` gateway with `default_concurrency` set; exceed it and expect `429` | verified on Redis 7 only |
| 5.7 | The gateway's authentication cache (`auth_cache_seconds`, default 30) is acceptable for key revocation, or set to 0 | Revoke a key and time how long the gateway still accepts it | pending |
| 5.8 | NetworkPolicies (`networkPolicy.enabled` in both charts) are enforced by your CNI and do not block the gateway to model pods, DNS or the scrape | Deploy with them on; call a model through the gateway | pending |
| 5.9 | TLS everywhere users connect (ingress or Gateway), and `Retry-After`/streaming survive your edge | `curl -N` through the edge | pending |
| 5.10 | Not built: log shipping (Loki, Alloy), OpenTelemetry tracing, GPU utilisation in `GET /api/v1/gpu/resources` | | **not done** |

## Phase 6: hardening and multi-cluster

| # | Item | How to verify | Status |
|---|---|---|---|
| 6.1 | Hub-and-spoke: the hub presents `Authorization: Bearer <upstreamAuth.tokenRef>` to remote clusters (ingress or Gateway API exposure). **The spoke must reject requests without it**: Neuronix does not configure that (use an ingress auth middleware or the Gateway's policy) | `curl` a model endpoint on the spoke without and with the token | gateway side tested; spoke side **not built** |
| 6.2 | The gateway can read the token file (`clusters.credentials` mounts it into the gateway as well as the worker) | Start the gateway; it refuses to start if a configured token cannot be read | pending |
| 6.3 | Two real clusters: an alias with `priority` fails over when one cluster is killed; traffic returns when it recovers | Phase 6 exit drill; watch `scripts/loadtest.py` | tested with fakes only |
| 6.4 | Load baselines (requests/s, p95 latency, TTFT, tokens/s) for the `mock` engine and for a real model, with the hardware recorded | `scripts/loadtest.py` against the stack | **not done** |
| 6.5 | The recovery drills in `docs/operations/runbooks.md` (leader kill, engine pod kill, Redis down, PostgreSQL failover, cluster loss) | Run each and compare with the expected outcome | **not done** |
| 6.6 | Rolling update handover on Kubernetes: no failed request while a template change rolls; `serving_generation` changes only when the new pods serve | Update a running deployment under load | pending (logic unit-tested) |
| 6.7 | Backup and restore of PostgreSQL with `pg_dump`/`pg_restore` as written in the runbook; the controller reconverges afterwards | Restore into a scratch database, point a worker at it | pending |
| 6.8 | Not built: model replica autoscaling (KEDA or a custom metrics adapter), OIDC login, image and chart signing (cosign), separation of duties for approvals | | **not done** |

(Later phases append their own sections.)
