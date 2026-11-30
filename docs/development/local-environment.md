# Local Development Environment (no GPU required)

**Status:** Tiers 0 and 1 are implemented (Phase 1). Tier 2 (kind) arrives in Phase 4 and the real-GPU profile in Phase 3.

## Goals

- Clone, `make setup`, `make up`: a working platform in minutes on a laptop **without an NVIDIA GPU**.
- `make check` and `make test` need no GPU, no Kubernetes, no Docker and no network.
- From Phase 3 the full flow (register, deploy to the mock runtime, stream a chat completion, delete) also works locally.

## Host setups

| Host | Setup |
|---|---|
| **Windows 11** | Docker Desktop with the **WSL2 backend** and an Ubuntu WSL distro. Run `make` from the WSL shell. Cloning into the WSL filesystem (`~/src`) is fastest; a checkout on `/mnt/c` also works because the Makefile then keeps the virtualenv in `~/.venvs/neuronix-platform`. `.gitattributes` forces LF line endings so the scripts run. |
| Linux | Docker Engine with Compose v2. |
| macOS | Docker Desktop or OrbStack. |
| Linux with an NVIDIA GPU (optional) | NVIDIA Container Toolkit, for the Phase 3 `gpu` profile. |

`make setup` checks `git`, `make`, `docker` (with Compose v2) and `uv`, installs dependencies and creates `.env` from `.env.example`.

## Tiers

| Tier | Command | What runs | Cluster adapter | Status |
|---|---|---|---|---|
| **0 Unit** | `make test` | pytest with in-memory fakes, sockets disabled | `fake` | implemented |
| **1 Compose** | `make up` | postgres, redis, s3, migrate, api, gateway, worker | `docker` | implemented; `make smoke-serving` runs the whole serving path on it |
| **2 Local K8s** | `make kind-up && make e2e` | kind, Helm chart, fake `nvidia.com/gpu` capacity, mock pods | `kubernetes` | adapter and charts verified offline (`make helm-check`); the kind e2e is **not built yet** |
| **3 Real GPU** | a GPU host or cluster | real vLLM | `docker` or `kubernetes` | adapter implemented; **needs a GPU host to verify** |

The Compose services:

| Service | Purpose | Host port (127.0.0.1) |
|---|---|---|
| `postgres` | PostgreSQL 16, source of truth | 5432 |
| `redis` | rate limits, caches | 6379 |
| `s3` + `s3-init` | S3-compatible store (RustFS, ADR-0016) and bucket creation | 9000 API, 9001 console |
| `migrate` | one-shot `neuronix db upgrade` | none |
| `api` / `gateway` / `worker` | the three process roles | 8000, 8080, none (worker metrics on 9100 inside the network) |

Profiles: `observability` (`make up PROFILES=observability`: Prometheus with the alert rules, and Grafana with the three Neuronix dashboards at http://localhost:3000). Later profiles add `registry` (MLflow) and `gpu` (vLLM). All ports are bound to `127.0.0.1` and credentials are local-only defaults from `.env`.

## Make targets

| Target | Action |
|---|---|
| `setup` | Check tools, install dependencies, create `.env` |
| `up` / `down` / `logs` / `ps` | Compose lifecycle (`PROFILES=...`, `SERVICE=...`) |
| `fmt` / `lint` / `typecheck` | ruff format and fix; ruff, import-linter and schema freshness; mypy |
| `test` / `test-integration` / `test-all` | unit; Postgres and Redis via testcontainers; both |
| `check` | `lint` + `typecheck` + `test`, the same as CI's fast lane |
| `schema` | Regenerate `configs/clusters/schema.json` |
| `db-upgrade` / `db-downgrade` | Run migrations against `NEURONIX_DATABASE_URL` |
| `observability-check` | `promtool` on the alert rules and Prometheus config, and `docker compose config` for the profile (needs Docker) |
| `helm-check` | Lint and render both Helm charts and validate the manifests with kubeconform (throwaway containers; needs Docker) |
| `smoke-serving` | End-to-end check of a running stack: upload, deploy, chat and stream, usage, delete (`NEURONIX_ADMIN_KEY=... make smoke-serving`) |

## Notes and gotchas

- **`docker compose up --wait` fails on one-shot containers** (`migrate`, `s3-init`) that exit 0. `make up` therefore names the long-running services explicitly.
- **testcontainers on Docker Desktop with WSL2:** the Ryuk reaper container may fail to publish its port. `make test-integration` sets `TESTCONTAINERS_RYUK_DISABLED=true` (the fixtures stop their own containers); override it with `TESTCONTAINERS_RYUK_DISABLED=false`.
- **Docker Desktop will not start with `MountVhd/HCS/ERROR_PATH_NOT_FOUND`:** its WSL distros are registered but their VHDs are missing. Unregister `docker-desktop` and `docker-desktop-data` (`wsl --unregister ...`, only if their folders under `%LOCALAPPDATA%\Docker\wsl` are empty) and restart Docker Desktop. Never unregister your own Ubuntu distro.
- **No Docker?** Point the integration suite at an existing PostgreSQL 15+ and Redis with `NEURONIX_TEST_POSTGRES_URL` and `NEURONIX_TEST_REDIS_URL` (see [testing.md](testing.md)).

## Configuration in development

- `.env` holds local-only values (ports, dev credentials). `configs/development.yaml` is selected by `NEURONIX_CONFIG_FILE` in Compose.
- A misspelled `NEURONIX__...` variable is an error, not a silent no-op.
- `configs/clusters/local-docker.yaml` is the profile for the `docker` adapter. Model containers join the Compose network `neuronix_default`, so the gateway reaches them by container name. The worker mounts `/var/run/docker.sock` to start them (development only: the socket is root-equivalent on the host; set `DOCKER_GID` if group 0 cannot read it).
- `runtimes.*` in `configs/development.yaml` names the engine images. The local `mock` engine and the model fetcher are the platform image itself (`neuronix:dev`, built by `make up`); there are deliberately no defaults for real engines (pin what you verified).
- The first deployment on a fresh database works before the worker's first cluster sync: the API records the declared cluster profile itself.

## Mock runtime

A real HTTP server speaking the OpenAI API, so the gateway, router and controller cannot tell it from an engine. It serves chat (SSE and non-SSE), completions and deterministic embeddings, exposes vLLM-style metric names, and injects behaviour through parameters: `ttft_ms`, `tpot_ms`, `output_tokens`, `startup_delay_s` (simulates `LOADING`), `fail_rate`/`fail_mode` (`500`, `503`, `hang`, `disconnect_mid_stream`) and `crash_after_s`. It makes the failure-recovery tests of spec §9 possible without GPUs.

## Fake GPUs in kind (Phase 4)

`scripts/kind-fake-gpu.sh` patches each node's `status.capacity` and `allocatable` with an `nvidia.com/gpu` extended resource and adds GPU Feature Discovery-style labels. Pods requesting the resource schedule normally and run the mock runtime. This tests scheduling, resource requests, unschedulable paths, selectors and tolerations from the cluster profile, the inventory API and endpoint discovery. It does not test real GPU execution or DCGM metrics (tier 3).
