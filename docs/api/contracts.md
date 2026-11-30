# API Contracts (v1)

**Status:** Draft contract. Once the endpoints are implemented, the generated OpenAPI documents (`docs/api/openapi-management.json` and `docs/api/openapi-inference.json`) become authoritative. CI fails if they change without being committed.

## 1. Conventions

| Topic | Management API `/api/v1/*` | Inference API `/v1/*` |
|---|---|---|
| Served by | `api` | `gateway` |
| Auth | `Authorization: Bearer <api key>` (OIDC later) | `Authorization: Bearer <api key>` |
| Errors | RFC 9457 `application/problem+json` with `type`, `title`, `status`, `detail`, `code` and `request_id` | OpenAI shape `{"error": {"message", "type", "code", "param"}}` |
| Pagination | Cursor based: `?limit=50&cursor=…`, returning `next_cursor` | — |
| Idempotency | `Idempotency-Key` header on `POST /deployments` and `POST /models/*/versions` | — |
| Tracing | `X-Request-ID` is accepted or generated and echoed back. W3C `traceparent` is propagated. | Same |
| Async ops | Return `202` with the resource. Clients poll `GET` for the state. | — |

## 2. Management endpoints

Spec endpoints are kept as they are. Additions are marked **+**.

| Method | Path | Role (min) | Notes |
|---|---|---|---|
| POST | `/api/v1/models` | developer | Creates the model shell |
| GET | `/api/v1/models` | viewer | Filters: `task`, `name`, `status` |
| GET | `/api/v1/models/{model_id}` | viewer | Includes versions summary |
| DELETE | `/api/v1/models/{model_id}` | project-admin | Soft delete (archive). Returns `409` if any version is deployed |
| **+** POST | `/api/v1/models/{model_id}/versions` | developer | Metadata only. Status is `registering` |
| **+** GET | `/api/v1/models/{model_id}/versions[/{version}]` | viewer | |
| **+** POST | `/api/v1/models/{model_id}/versions/{version}/uploads` | developer | Returns presigned multipart URLs |
| **+** POST | `/api/v1/models/{model_id}/versions/{version}/uploads/{upload_id}/complete` | developer | Verifies the upload and sets `ready` |
| **+** POST | `/api/v1/models/{model_id}/versions/{version}/import` | developer | Hub import. Returns `202` with a job reference |
| **+** POST/GET | `/api/v1/models/{model_id}/versions/{version}/approvals` | project-admin / platform-admin (GET: viewer) | `{"environment": "production", "decision": "approved\|rejected"}`. A deployment to a cluster whose `environment` is in `approvals.required_environments` (default `production`) is refused with `422 approval_required` unless the version is approved for it |
| POST | `/api/v1/deployments` | developer | Returns `202`, state `PENDING` |
| GET | `/api/v1/deployments` | viewer | Filters: `state`, `cluster`, `model` |
| GET | `/api/v1/deployments/{deployment_id}` | viewer | Includes state, reason, endpoints and the last 20 events |
| **+** PATCH | `/api/v1/deployments/{deployment_id}` | developer | Replicas, params. Bumps `generation` |
| **+** GET | `/api/v1/deployments/{deployment_id}/events` | viewer | Paginated |
| DELETE | `/api/v1/deployments/{deployment_id}` | developer | Returns `202`, state `TERMINATING` |
| **+** POST/GET/PATCH/DELETE | `/api/v1/aliases[/{alias_id}]` | developer | Weighted and priority targets |
| GET | `/api/v1/clusters` | viewer | Read-only. Clusters are declared by profile (ADR-0009) |
| GET | `/api/v1/clusters/{cluster_id}` | viewer | Status, capabilities, GPU classes and inventory |
| GET | `/api/v1/gpu/resources` | viewer | `?cluster_id=`. Shows allocatable and allocated counts per class, and utilization if the metrics source is configured |
| GET | `/api/v1/metrics` | viewer | A **summary** JSON (requests, tokens, error rate per model, over a window). The Prometheus exposition is on `/metrics` of each process, unauthenticated, cluster-internal only |
| **+** POST/GET/DELETE | `/api/v1/api-keys[/{key_id}]` | project-admin | The secret is returned only on create. `service_account` creates a service principal with `role`; a key can only grant roles whose permissions the caller already holds |
| **+** POST | `/api/v1/api-keys/{key_id}/rotate` | project-admin | Issues a replacement with the same owner, scopes, expiry and quota; the old key works for `grace_hours` (default 24; 0 revokes it now) |
| **+** GET | `/api/v1/me` | any key | The caller's principal, roles and key scopes |
| **+** DELETE | `/api/v1/models/{model_id}/versions/{version}/uploads/{upload_id}` | developer | Aborts an open upload (aborts the S3 multipart uploads) |
| **+** GET | `/api/v1/usage` | viewer | Aggregated by key, model or day |
| **+** GET | `/api/v1/audit-logs` | platform-admin | |
| **+** GET | `/api/v1/engines` | viewer | Registered runtime adapters, their capabilities and parameter JSON schemas |

### Example: create a deployment

```http
POST /api/v1/deployments
Idempotency-Key: 7d6f…
Content-Type: application/json

{
  "slug": "qwen3-8b-prod",
  "model_id": "mdl_01J…",
  "version": "1.0.0",
  "cluster": "gpu-cluster-a",
  "engine": "vllm",
  "gpu_class": "a100-80g",
  "gpus_per_replica": 1,
  "replicas": 2,
  "min_ready": 1,
  "engine_params": { "max_model_len": 32768, "gpu_memory_utilization": 0.9 },
  "timeouts": { "loading_seconds": 1800 }
}
```

```http
202 Accepted
{ "id": "dep_01J…", "slug": "qwen3-8b-prod", "state": "PENDING", "generation": 1, "endpoint": null, ... }
```

`engine_params` is validated against that engine's `params_model` JSON schema, which `GET /api/v1/engines` publishes. Unknown keys are rejected. A raw `extra_args` escape hatch exists, but only `platform-admin` may use it.

## 3. Inference endpoints

| Method | Path | Notes |
|---|---|---|
| POST | `/v1/chat/completions` | `stream` true or false. The `model` value is an alias or a deployment slug |
| POST | `/v1/completions` | |
| POST | `/v1/embeddings` | Routed only to deployments of `task=embedding` |
| GET | `/v1/models` | Names visible to the key's project that have at least one READY endpoint |
| GET | `/health` | Liveness of the gateway process only |
| GET | `/ready` | The gateway has an endpoint snapshot and Redis is reachable. It does **not** depend on model availability |

Request bodies are passed through to the engine with three changes: the `model` value is rewritten, `stream_options` may be injected, and platform-only fields are removed. Fields the platform does not understand are forwarded. This preserves compatibility with engine-specific sampling parameters, subject to a configurable denylist.

## 4. Error codes

| HTTP | `code` | When |
|---|---|---|
| 400 | `invalid_request` | Schema validation failed |
| 401 | `invalid_api_key` | Missing, unknown, revoked or expired key |
| 403 | `permission_denied` | RBAC denied the action |
| 404 | `model_not_found` / `not_found` | Unknown model name or resource |
| 409 | `conflict` / `version_in_use` / `idempotency_mismatch` | State conflict |
| 413 | `request_too_large` | The body cap was exceeded |
| 422 | `engine_params_invalid` / `no_fit` | Deployment validation failed |
| 429 | `rate_limit_exceeded` / `quota_exceeded` | Quota hit. Includes `Retry-After` |
| 502 | `upstream_error` | The engine returned a malformed response or the connection broke after the stream started |
| 503 | `model_not_ready` / `overloaded` | No ready endpoint, or all are at their in-flight cap. Includes `Retry-After` |
| 504 | `upstream_timeout` | A TTFT, idle or total timeout fired |


Phase 3 implements the deployment, cluster, GPU, engine, alias, usage and metrics endpoints above and the inference endpoints of the next section. Known gaps: `GET /api/v1/gpu/resources` reports allocation but `utilization` is `null` until a metrics source exists (Phase 5); `/v1/embeddings` is routed by name and not yet restricted to `task=embedding` deployments; only an RPM limit exists (no TPM or concurrency quota).

## 5. Upload protocol (implemented in Phase 2)

Artifacts never pass through the API process. The client announces its files, receives presigned
URLs for the S3 endpoint it can reach (`storage.public_endpoint_url`), uploads directly, then
completes the session.

```http
POST /api/v1/models/{model_id}/versions/{version}/uploads
{ "files": [ {"path": "config.json", "size": 41, "sha256": "<optional hex>"},
             {"path": "model-00001.safetensors", "size": 11534336} ] }

201 { "upload_id": "upl_...", "expires_at": "...",
      "files": [ {"path": "config.json", "mode": "single", "part_size": 67108864, "upload_url": "https://s3/..."},
                 {"path": "model-00001.safetensors", "mode": "multipart", "part_size": 5242880,
                  "parts": [ {"part_number": 1, "url": "..."}, ... ]} ] }
```

- `mode: single` (size at most one part): `PUT` the whole file to `upload_url`.
- `mode: multipart`: `PUT` each slice (`part_size` bytes, the last may be smaller) to its URL and keep the `ETag` response header.
- Complete: `POST .../uploads/{upload_id}/complete` with `{"files": [{"path": "...", "parts": [{"part_number": 1, "etag": "..."}]}]}` (multipart files only).
- The server completes the multipart uploads, then asks the store for every file's size and rejects the upload on any mismatch (the version becomes `failed`).
- Files announced with a `sha256` are hashed by the worker (`artifact_verify` job). The version stays `registering` until that passes, then becomes `ready`; a mismatch makes it `failed` with `extra.error`. Without checksums the version is `ready` right after the size check.
- Starting a new upload for the same version aborts the previous open one. A `ready` version is immutable.
- Hub import (`POST .../import`) runs as a `hub_import` job and ends in the same states.
