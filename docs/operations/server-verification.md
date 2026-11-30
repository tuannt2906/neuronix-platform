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

(Later phases append their own sections.)
